"""
native_flow/cog.py — Native DAG Workflow Automation Studio Cog
(Gen 6.0 Pillar 13: Features 73–98 + 24/7 Zero-CLI Autonomous Runtime).

Commands (/flow group — 20 subcommands <= 25 Discord limit):
  create, view, add-node, connect, toggle, list, delete,
  test, runs, replay, versions, templates, export, import,
  publish-trigger, stats, pin, assert, quick, autopilot

Background 24/7 Autonomous Loops (zero CLI needed):
  - cron_interval_loop (60s)
  - suspended_resume_loop (30s)
  - priority_queue_loop (15s)
  - self_healing_watchdog_loop (5m)
  + Startup re-hydration of persistent Discord trigger panels & approval gates
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.security import rate_limit_check
from locales.i18n import t
from native_flow import (
    blueprints,
    daemon,
    engine as nf_engine,
    event_bus,
    math_nodes,
    renderer,
    store as nf_store,
    validator as nf_validator,
    views as nf_views,
)
from native_flow.models import CapabilityManifest, EdgeDef, NodeDef
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


class NativeFlowCog(commands.Cog, name="NativeFlow"):
    """Self-Contained n8n-Style DAG Workflow Automation Studio & 24/7 Autonomous Runtime."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._views_rehydrated = False
        self.cron_interval_loop.start()
        self.suspended_resume_loop.start()
        self.priority_queue_loop.start()
        self.self_healing_watchdog_loop.start()

    def cog_unload(self) -> None:
        self.cron_interval_loop.cancel()
        self.suspended_resume_loop.cancel()
        self.priority_queue_loop.cancel()
        self.self_healing_watchdog_loop.cancel()

    @staticmethod
    def _is_guild_admin(interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            return False
        perms = getattr(interaction.user, "guild_permissions", None)
        return bool(perms and (perms.administrator or perms.manage_guild))

    async def _require_workflow_access(
        self, interaction: discord.Interaction, workflow_id: int, lang: str
    ):
        wf = await nf_store.get_workflow(workflow_id)
        if not wf:
            await interaction.followup.send(t("flow_not_found", lang, wf_id=workflow_id), ephemeral=True)
            return None
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        if wf.guild_id is not None:
            if gid != wf.guild_id or (wf.owner_id != uid and not self._is_guild_admin(interaction)):
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return None
        elif wf.owner_id != uid:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return None
        return wf

    # ═════════════════════════════════════════════════════════════════════════
    # 24/7 Zero-CLI Autonomous Background Daemon Loops
    # ═════════════════════════════════════════════════════════════════════════

    @tasks.loop(seconds=60)
    async def cron_interval_loop(self) -> None:
        try:
            await daemon.run_cron_and_interval_tick(self.bot)
        except Exception as exc:
            log.error("NativeFlow cron_interval_loop error: %s", exc)

    @cron_interval_loop.before_loop
    async def _before_cron(self) -> None:
        await self.bot.wait_until_ready()
        if not self._views_rehydrated:
            self._views_rehydrated = True
            try:
                cnt = await daemon.rehydrate_persistent_views(self.bot)
                if cnt:
                    log.info("NativeFlow re-hydrated %d persistent Discord views on startup", cnt)
            except Exception as exc:
                log.debug("NativeFlow view rehydration error: %s", exc)

    @tasks.loop(seconds=30)
    async def suspended_resume_loop(self) -> None:
        try:
            await daemon.run_suspended_resume_tick(self.bot)
        except Exception as exc:
            log.error("NativeFlow suspended_resume_loop error: %s", exc)

    @suspended_resume_loop.before_loop
    async def _before_suspended(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=15)
    async def priority_queue_loop(self) -> None:
        try:
            await daemon.run_priority_queue_drain_tick(self.bot)
        except Exception as exc:
            log.error("NativeFlow priority_queue_loop error: %s", exc)

    @priority_queue_loop.before_loop
    async def _before_queue(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    async def self_healing_watchdog_loop(self) -> None:
        try:
            stats = await daemon.run_self_healing_watchdog_tick(self.bot)
            if stats["circuits_healed"] or stats["dlq_auto_replayed"]:
                log.info("NativeFlow self-heal cycle: %s", stats)
        except Exception as exc:
            log.error("NativeFlow self_healing_watchdog_loop error: %s", exc)

    @self_healing_watchdog_loop.before_loop
    async def _before_watchdog(self) -> None:
        await self.bot.wait_until_ready()

    # ═════════════════════════════════════════════════════════════════════════
    # Feature 74 — Multi-Source Discord Gateway Trigger Listeners
    # ═════════════════════════════════════════════════════════════════════════

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return
        await event_bus.dispatch_event(
            self.bot,
            trigger_kind="trigger_discord",
            event_type="message_create",
            guild_id=str(message.guild.id),
            payload={
                "message_id": str(message.id),
                "channel_id": str(message.channel.id),
                "user_id": str(message.author.id),
                "content": message.content or "",
            },
            dedup_key=f"msg:{message.id}",
        )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if not payload.guild_id or (payload.member and payload.member.bot):
            return
        await event_bus.dispatch_event(
            self.bot,
            trigger_kind="trigger_discord",
            event_type="reaction_add",
            guild_id=str(payload.guild_id),
            payload={
                "message_id": str(payload.message_id),
                "channel_id": str(payload.channel_id),
                "user_id": str(payload.user_id),
                "emoji": str(payload.emoji),
            },
            dedup_key=f"rxadd:{payload.message_id}:{payload.user_id}:{payload.emoji}",
        )

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        if not payload.guild_id:
            return
        await event_bus.dispatch_event(
            self.bot,
            trigger_kind="trigger_discord",
            event_type="reaction_remove",
            guild_id=str(payload.guild_id),
            payload={
                "message_id": str(payload.message_id),
                "channel_id": str(payload.channel_id),
                "user_id": str(payload.user_id),
                "emoji": str(payload.emoji),
            },
        )

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        if not thread.guild:
            return
        await event_bus.dispatch_event(
            self.bot,
            trigger_kind="trigger_discord",
            event_type="thread_create",
            guild_id=str(thread.guild.id),
            payload={"thread_id": str(thread.id), "channel_id": str(thread.parent_id or ""), "name": thread.name},
            dedup_key=f"th:{thread.id}",
        )

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if member.bot or not member.guild or before.channel == after.channel:
            return
        ev = "voice_join" if after.channel is not None else "voice_leave"
        await event_bus.dispatch_event(
            self.bot,
            trigger_kind="trigger_discord",
            event_type=ev,
            guild_id=str(member.guild.id),
            payload={
                "user_id": str(member.id),
                "channel_id": str((after.channel or before.channel).id),
            },
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.bot or not after.guild:
            return
        old_r = {r.id for r in before.roles}
        new_r = {r.id for r in after.roles}
        if old_r == new_r:
            return
        added = [str(r) for r in (new_r - old_r)]
        removed = [str(r) for r in (old_r - new_r)]
        await event_bus.dispatch_event(
            self.bot,
            trigger_kind="trigger_discord",
            event_type="role_update",
            guild_id=str(after.guild.id),
            payload={"user_id": str(after.id), "added_roles": added, "removed_roles": removed},
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot or not member.guild:
            return
        await event_bus.dispatch_event(
            self.bot,
            trigger_kind="trigger_discord",
            event_type="member_join",
            guild_id=str(member.guild.id),
            payload={"user_id": str(member.id), "username": member.display_name},
            dedup_key=f"join:{member.guild.id}:{member.id}",
        )

    @commands.Cog.listener()
    async def on_scheduled_event_update(
        self, before: discord.ScheduledEvent, after: discord.ScheduledEvent
    ) -> None:
        if not after.guild or before.status == after.status:
            return
        if after.status == discord.EventStatus.active:
            await event_bus.dispatch_event(
                self.bot,
                trigger_kind="trigger_discord",
                event_type="scheduled_event_start",
                guild_id=str(after.guild.id),
                payload={"event_id": str(after.id), "name": after.name},
                dedup_key=f"sev:{after.id}",
            )

    # ═════════════════════════════════════════════════════════════════════════
    # /flow Slash Command Group (20 subcommands <= 25 Discord limit)
    # ═════════════════════════════════════════════════════════════════════════

    flow_group = app_commands.Group(
        name="flow",
        description="⚡ สตูดิโอสร้าง Workflow DAG อัตโนมัติสไตล์ n8n ในบอท 100% / Native DAG workflow studio",
    )

    @flow_group.command(name="create", description="➕ สร้าง Workflow DAG ใหม่ / Create a new DAG workflow")
    @app_commands.describe(
        name="ชื่อ Workflow / Workflow name",
        trigger_type="ชนิดจุดเริ่มต้น (event/cron/discord/signal/manual) / Initial trigger kind",
        trigger_config="ค่าตั้งต้น Trigger (เช่น task.created หรือ 0 9 * * *) / Trigger event or cron",
        priority_tier="ระดับคิว 0=Realtime, 1=Standard, 2=Background / Queue priority tier",
        business_hours_only="พักคิวนอกเวลางาน (True/False) / Defer outside business hours",
    )
    @app_commands.choices(
        trigger_type=[
            app_commands.Choice(name="🔔 Internal Bot Event (task/sprint/sla)", value="trigger_event"),
            app_commands.Choice(name="⏰ 5-Field Cron Schedule", value="trigger_cron"),
            app_commands.Choice(name="💬 Discord Gateway Event", value="trigger_discord"),
            app_commands.Choice(name="📡 Pub/Sub Signal Topic", value="trigger_signal"),
            app_commands.Choice(name="🖱️ Manual / Button Panel", value="trigger_manual"),
        ]
    )
    @rate_limit_check("command")
    async def flow_create(
        self,
        interaction: discord.Interaction,
        name: str,
        trigger_type: str = "trigger_event",
        trigger_config: str = "task.created",
        priority_tier: int = 1,
        business_hours_only: bool = False,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        cfg = (
            {"cron": trigger_config} if trigger_type == "trigger_cron"
            else ({"topic": trigger_config} if trigger_type == "trigger_signal" else {"event": trigger_config})
        )
        init_node = NodeDef(id="trig", kind=trigger_type, name=f"Trigger ({trigger_config[:20]})", config=cfg)
        try:
            wf = await nf_store.create_workflow(
                guild_id=gid,
                owner_id=uid,
                name=name,
                nodes=[init_node],
                edges=[],
                manifest=CapabilityManifest(),
                priority_tier=priority_tier,
                business_hours_only=business_hours_only,
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t("flow_created_ok", lang, wf_id=wf.workflow_id, name=wf.name), ephemeral=True
        )

    @flow_group.command(name="view", description="🗺️ ดูกราฟ Workflow DAG เป็นภาพ Pillow PNG / View workflow DAG canvas")
    @app_commands.describe(workflow_id="รหัส Workflow / Workflow ID")
    @rate_limit_check("command")
    async def flow_view(self, interaction: discord.Interaction, workflow_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        png = await asyncio.to_thread(renderer.render_workflow_dag_png, wf)
        report = nf_validator.validate_workflow(wf)
        embed = discord.Embed(
            title=f"⚡ Workflow #{wf.workflow_id}: {wf.name} (v{wf.version})",
            description=(
                f"**Status:** `{wf.status.upper()}` · **Tier:** `P{wf.priority_tier}` · "
                f"**Nodes:** `{len(wf.nodes)}` · **Edges:** `{len(wf.edges)}` · **Runs:** `{wf.run_count}`\n"
                f"**Validator:** {'✅ Valid DAG' if report.valid else '❌ ' + '; '.join(report.errors[:2])}"
            )[:4096],
            color=0x57F287 if wf.status == "active" else 0x5865F2,
        )
        embed.set_image(url="attachment://workflow_dag.png")
        embed.set_footer(text="Open interactive SVG editor with /portal flow")
        await interaction.followup.send(
            embed=embed, file=discord.File(png, filename="workflow_dag.png"), ephemeral=True
        )

    @flow_group.command(name="add-node", description="🧩 เพิ่มโหนดเข้า Workflow DAG / Add a typed node to a workflow")
    @app_commands.describe(
        workflow_id="รหัส Workflow / Workflow ID",
        node_id="รหัสโหนดสั้นๆ เช่น chk1, act1 / Short unique node ID",
        kind="ชนิดโหนด / Node type",
        name="ชื่อที่แสดงบนกราฟ / Display label",
        config_json="ตั้งค่าโหนดรูปแบบ JSON / Node config as JSON object",
        retry_max="จำนวนครั้งที่ลองใหม่ (0-5) / Retry attempts (0-5)",
        continue_on_fail="ส่งต่อพอร์ต error เมื่อล้มเหลว / Route failure to error port",
    )
    @app_commands.choices(
        kind=[
            app_commands.Choice(name="🔀 IF Condition Branch", value="if"),
            app_commands.Choice(name="🎛️ Switch Multi-Branch (up to 8)", value="switch"),
            app_commands.Choice(name="🔎 Filter Item Stream", value="filter"),
            app_commands.Choice(name="✏️ Set / Map Transform Fields", value="set"),
            app_commands.Choice(name="📦 SplitInBatches", value="split_in_batches"),
            app_commands.Choice(name="📊 Aggregate (COUNT/SUM/AVG)", value="aggregate"),
            app_commands.Choice(name="🔗 Merge Branches", value="merge"),
            app_commands.Choice(name="⏳ Durable Wait / Delay", value="wait"),
            app_commands.Choice(name="✋ Human Approval / Quorum Gate", value="approval"),
            app_commands.Choice(name="📋 Native Task Action", value="action_task"),
            app_commands.Choice(name="💬 Discord Action (Embed/DM/Role)", value="action_discord"),
            app_commands.Choice(name="🧮 WSJF Math Prioritizer", value="math_wsjf"),
            app_commands.Choice(name="⚖️ Hungarian Optimal Assign", value="math_hungarian"),
            app_commands.Choice(name="🛠️ Utility (Regex/Sort/CSV/Diff/HMAC)", value="utility"),
            app_commands.Choice(name="🛡️ Debounce Coalescer", value="debounce"),
            app_commands.Choice(name="🚦 Rate-Limit Token Bucket", value="rate_limit"),
            app_commands.Choice(name="⚡ Parallel Map-Reduce / Race / Quorum", value="parallel"),
            app_commands.Choice(name="📡 Emit Pub/Sub Signal", value="emit_signal"),
            app_commands.Choice(name="💾 Static Data Store", value="static_data"),
            app_commands.Choice(name="🔁 Execute Sub-Workflow", value="sub_workflow"),
            app_commands.Choice(name="♻️ FSM State Transition (Saga)", value="fsm_transition"),
        ]
    )
    @rate_limit_check("command")
    async def flow_add_node(
        self,
        interaction: discord.Interaction,
        workflow_id: int,
        node_id: str,
        kind: str,
        name: str,
        config_json: str = "{}",
        retry_max: int = 0,
        continue_on_fail: bool = False,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        try:
            cfg = json.loads(config_json) if config_json.strip() else {}
            if not isinstance(cfg, dict):
                raise ValueError("config_json must be a JSON object.")
        except Exception as exc:
            await interaction.followup.send(f"❌ Invalid config_json: {exc}", ephemeral=True)
            return

        clean_id = node_id.strip()[:40]
        retry_max = max(0, min(5, retry_max))
        wf.nodes = [n for n in wf.nodes if n.id != clean_id]
        wf.nodes.append(
            NodeDef(
                id=clean_id, kind=kind, name=name[:60], config=cfg,
                retry_max=retry_max, continue_on_fail=continue_on_fail,
            )
        )
        report = nf_validator.validate_workflow(wf)
        if not report.valid:
            await interaction.followup.send(
                "❌ Blocked by DAG Pre-Flight Validator:\n• " + "\n• ".join(report.errors),
                ephemeral=True,
            )
            return
        saved = await nf_store.save_workflow_dag(wf, actor_id=uid, change_summary=f"Add node {clean_id} ({kind})")
        await interaction.followup.send(
            f"✅ Added node `{clean_id}` (`{kind}`) to Workflow **#{saved.workflow_id}** (now `v{saved.version}`).",
            ephemeral=True,
        )

    @flow_group.command(name="connect", description="🔗 เชื่อมเส้นระหว่าง 2 โหนดพร้อมตรวจ Cycle / Connect two DAG nodes")
    @app_commands.describe(
        workflow_id="รหัส Workflow / Workflow ID",
        source_id="รหัสโหนดต้นทาง / Source node ID",
        target_id="รหัสโหนดปลายทาง / Target node ID",
        source_port="พอร์ตขาออก (main/true/false/approved/rejected/timeout/error/case_0..7) / Output port",
    )
    @rate_limit_check("command")
    async def flow_connect(
        self,
        interaction: discord.Interaction,
        workflow_id: int,
        source_id: str,
        target_id: str,
        source_port: str = "main",
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return

        wf.edges.append(EdgeDef(source=source_id.strip(), target=target_id.strip(), source_port=source_port.strip().lower()))
        report = nf_validator.validate_workflow(wf)
        if not report.valid:
            await interaction.followup.send("❌ Blocked by DAG Pre-Flight Validator:\n• " + "\n• ".join(report.errors), ephemeral=True)
            return

        saved = await nf_store.save_workflow_dag(wf, actor_id=uid, change_summary=f"Connect {source_id}:{source_port}->{target_id}")
        await interaction.followup.send(
            f"🔗 Connected `{source_id}:{source_port}` ➔ `{target_id}` on Workflow **#{saved.workflow_id}** (`v{saved.version}`).",
            ephemeral=True,
        )

    @flow_group.command(name="toggle", description="🟢 เปิด/หยุดการทำงานของ Workflow (ผ่าน Pre-Flight Validator) / Toggle workflow")
    @app_commands.describe(workflow_id="รหัส Workflow / Workflow ID", active="เปิด (True) หรือ หยุดชั่วคราว (False) / Activate or pause")
    @rate_limit_check("command")
    async def flow_toggle(self, interaction: discord.Interaction, workflow_id: int, active: bool) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        if active:
            report = nf_validator.validate_workflow(wf)
            if not report.valid:
                await interaction.followup.send("❌ Cannot activate — Pre-Flight failed:\n• " + "\n• ".join(report.errors), ephemeral=True)
                return
        updated = await nf_store.set_workflow_status(wf.workflow_id, "active" if active else "paused")
        st = updated.status if updated else ("active" if active else "paused")
        await interaction.followup.send(f"{'🟢 Activated' if st == 'active' else '⏸️ Paused'} Workflow **#{wf.workflow_id}** (`{wf.name}`).", ephemeral=True)

    @flow_group.command(name="list", description="📋 ดูรายการ Workflow ทั้งหมดในเซิร์ฟเวอร์ / List NativeFlow workflows")
    @rate_limit_check("command")
    async def flow_list(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wfs = await nf_store.list_workflows(gid, owner_id=uid)
        embed = discord.Embed(title=t("flow_list_title", lang)[:256], color=0x5865F2)
        if not wfs:
            embed.description = t("flow_list_empty", lang)
        else:
            st_ico = {"active": "🟢", "paused": "⏸️", "draft": "📝", "circuit_open": "🔌"}
            lines = [
                f"{st_ico.get(w.status, '▫️')} `#{w.workflow_id}` **{w.name[:45]}** "
                f"(`v{w.version}` · P{w.priority_tier} · `{w.run_count}` runs){' 🤖' if w.is_autopilot else ''}"
                for w in wfs[:20]
            ]
            embed.description = "\n".join(lines)[:4096]
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @flow_group.command(name="delete", description="🗑️ ลบ Workflow / Delete a NativeFlow workflow")
    @app_commands.describe(workflow_id="รหัส Workflow / Workflow ID")
    @rate_limit_check("command")
    async def flow_delete(self, interaction: discord.Interaction, workflow_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        await nf_store.delete_workflow(wf.workflow_id)
        await interaction.followup.send(f"🗑️ Deleted Workflow **#{wf.workflow_id}** (`{wf.name}`).", ephemeral=True)

    @flow_group.command(name="test", description="🧪 ทดสอบ Dry-Run Debugger + ภาพ Trace PNG (ไม่แก้ DB จริง) / Dry-run workflow")
    @app_commands.describe(
        workflow_id="รหัส Workflow / Workflow ID",
        mock_payload_json="JSON ข้อมูลจำลองสำหรับทดสอบ / Optional mock payload JSON",
    )
    @rate_limit_check("command")
    async def flow_test(
        self, interaction: discord.Interaction, workflow_id: int, mock_payload_json: str = '{"task_id": 1, "task": "Sample", "priority": 6}'
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        try:
            raw = json.loads(mock_payload_json)
            items = raw if isinstance(raw, list) else [raw]
        except Exception as exc:
            await interaction.followup.send(f"❌ Invalid mock_payload_json: {exc}", ephemeral=True)
            return

        res = await nf_engine.execute_workflow(wf, items=items, bot=self.bot, trigger_type="dry_run", dry_run=True)
        trace_dicts = [s.to_dict() for s in res.trace]
        png = await asyncio.to_thread(
            renderer.render_workflow_dag_png, wf, trace_steps=trace_dicts,
            title_override=f"Dry-Run Trace #{wf.workflow_id}: {res.status.upper()} ({res.total_ms:.1f}ms)",
        )
        lines = [f"• `{s.node_id}` ({s.kind}): **{s.status}** `{s.duration_ms:.1f}ms` (in:{s.input_count})" for s in res.trace[:12]]
        embed = discord.Embed(
            title=f"🧪 Dry-Run Debugger — Workflow #{wf.workflow_id}",
            description=f"**Status:** `{res.status}` · **Total:** `{res.total_ms:.1f}ms`\n\n" + ("\n".join(lines) or "No steps executed."),
            color=0x57F287 if res.status == "dry_run" else 0xED4245,
        )
        embed.set_image(url="attachment://dry_run_trace.png")
        await interaction.followup.send(embed=embed, file=discord.File(png, filename="dry_run_trace.png"), ephemeral=True)

    @flow_group.command(name="runs", description="📜 ดูประวัติการรันล่าสุดของ Workflow / View recent execution runs")
    @app_commands.describe(workflow_id="รหัส Workflow / Workflow ID")
    @rate_limit_check("command")
    async def flow_runs(self, interaction: discord.Interaction, workflow_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        runs = await nf_store.list_recent_runs(wf.workflow_id, limit=10)
        lines = [
            f"• Run `#{r['run_id']}` — `{r['status']}` (`{r['trigger_type']}`){' 🧪' if r.get('is_dry_run') else ''}"
            + (f" — ❌ {str(r['error_message'])[:60]}" if r.get("error_message") else "")
            for r in runs
        ]
        embed = discord.Embed(
            title=f"📜 Recent Runs — Workflow #{wf.workflow_id}",
            description="\n".join(lines)[:4096] or "No runs recorded yet.",
            color=0x5865F2,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @flow_group.command(name="replay", description="♻️ กด Replay งานที่ล้มเหลวจาก Dead-Letter Queue (DLQ) / Replay a DLQ entry")
    @app_commands.describe(dlq_id="รหัส DLQ (เว้นว่างเพื่อดูรายการ DLQ ที่ค้าง) / DLQ ID to replay")
    @rate_limit_check("command")
    async def flow_replay(self, interaction: discord.Interaction, dlq_id: Optional[int] = None) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        if dlq_id is None:
            pending = (
                await nf_store.list_pending_dlq(
                    gid,
                    limit=15,
                    owner_id=None if self._is_guild_admin(interaction) else uid,
                )
                if gid is not None
                else await nf_store.list_pending_dlq(None, limit=15, owner_id=uid)
            )
            if not pending:
                await interaction.followup.send("✅ Dead-Letter Queue is clean (0 pending failures).", ephemeral=True)
                return
            lines = [f"• DLQ `#{e['dlq_id']}` (WF `#{e['workflow_id']}` node `{e['failed_node_id']}`): {str(e['error_message'])[:70]}" for e in pending]
            await interaction.followup.send(embed=discord.Embed(title="📥 Pending Dead-Letter Queue", description="\n".join(lines)[:4096], color=0xED4245), ephemeral=True)
            return

        entry = await nf_store.get_dlq_entry(dlq_id)
        if not entry:
            await interaction.followup.send(f"❌ DLQ entry `#{dlq_id}` not found.", ephemeral=True)
            return
        wf = await self._require_workflow_access(interaction, int(entry["workflow_id"]), lang)
        if not wf:
            return
        raw_p = entry.get("payload_json")
        payload = json.loads(raw_p) if isinstance(raw_p, str) else list(raw_p or [{}])
        res = await nf_engine.execute_workflow(wf, items=payload, bot=self.bot, trigger_type="dlq_replay")
        if res.status in ("completed", "suspended"):
            await nf_store.mark_dlq_replayed(dlq_id, auto_retry_inc=False)
        await interaction.followup.send(f"♻️ Replayed DLQ `#{dlq_id}` on WF `#{wf.workflow_id}` → `{res.status}` (`{res.total_ms:.1f}ms`).", ephemeral=True)

    @flow_group.command(name="versions", description="🕒 ดูเวอร์ชัน Snapshot, Diff และ Rollback / List versions or rollback")
    @app_commands.describe(workflow_id="รหัส Workflow / Workflow ID", rollback_to="หมายเลขเวอร์ชันที่ต้องการ Rollback / Version number to rollback")
    @rate_limit_check("command")
    async def flow_versions(self, interaction: discord.Interaction, workflow_id: int, rollback_to: Optional[int] = None) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return

        if rollback_to is not None:
            try:
                rolled = await nf_store.rollback_workflow_version(wf.workflow_id, rollback_to, uid)
                await interaction.followup.send(f"⏪ Rolled back Workflow **#{rolled.workflow_id}** to `v{rollback_to}` (saved as `v{rolled.version}`).", ephemeral=True)
            except Exception as exc:
                await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        vers = await nf_store.list_versions(wf.workflow_id, limit=10)
        lines = [f"• **v{v['version_num']}** — {v.get('change_summary') or 'Snapshot'} (by <@{v['created_by']}>)" for v in vers]
        if len(vers) >= 2:
            d0 = json.loads(vers[1]["dag_json"]) if isinstance(vers[1]["dag_json"], str) else vers[1]["dag_json"]
            d1 = json.loads(vers[0]["dag_json"]) if isinstance(vers[0]["dag_json"], str) else vers[0]["dag_json"]
            diff = nf_store.compute_dag_diff(d0, d1)
            lines.append(f"\n**Latest Diff (`v{vers[1]['version_num']} → v{vers[0]['version_num']}`):** +Nodes `{diff['added_nodes']}` · -Nodes `{diff['removed_nodes']}` · +Edges `{len(diff['added_edges'])}`")
        await interaction.followup.send(embed=discord.Embed(title=f"🕒 Versions — Workflow #{wf.workflow_id}", description="\n".join(lines)[:4096], color=0x5865F2), ephemeral=True)

    @flow_group.command(name="templates", description="📦 ติดตั้ง Blueprint Workflow สำเร็จรูป 12 ชุด / Browse & deploy flow blueprints")
    @app_commands.describe(template_key="เลือกเทมเพลตที่ต้องการติดตั้งทันที (เว้นว่างเพื่อดูทั้งหมด) / Blueprint key to deploy")
    @app_commands.choices(
        template_key=[
            app_commands.Choice(name=f"{bp.emoji} {bp.name[:85]}", value=bp.key)
            for bp in blueprints.BUILT_IN_BLUEPRINTS[:25]
        ]
    )
    @rate_limit_check("command")
    async def flow_templates(self, interaction: discord.Interaction, template_key: Optional[str] = None) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        if not template_key:
            lines = [
                f"{bp.emoji} **`{bp.key}`** — {bp.name}\n   ╰ {bp.description_th if lang == 'th' else bp.description_en}"
                for bp in blueprints.BUILT_IN_BLUEPRINTS
            ]
            await interaction.followup.send(
                embed=discord.Embed(title="📦 Built-In NativeFlow Blueprints (12)", description="\n".join(lines)[:4096], color=0x5865F2),
                ephemeral=True,
            )
            return

        bp = blueprints.BLUEPRINT_BY_KEY.get(template_key)
        if not bp:
            await interaction.followup.send(f"❌ Blueprint `{template_key}` not found.", ephemeral=True)
            return
        wf = await nf_store.create_workflow(
            guild_id=gid,
            owner_id=uid,
            name=bp.name,
            description=bp.description_en,
            nodes=[NodeDef.from_dict(n) for n in bp.nodes],
            edges=[EdgeDef.from_dict(e) for e in bp.edges],
            manifest=CapabilityManifest(),
            status="active",
            priority_tier=bp.priority_tier,
            business_hours_only=bp.business_hours_only,
            is_autopilot=bp.is_autopilot,
            autopilot_key=bp.key if bp.is_autopilot else None,
        )
        await interaction.followup.send(f"🚀 Deployed & Activated **{bp.name}** as Workflow **#{wf.workflow_id}**!", ephemeral=True)

    @flow_group.command(name="export", description="📤 ส่งออกไฟล์ .flow.json พกพาข้ามเซิร์ฟเวอร์ / Export portable .flow.json")
    @app_commands.describe(workflow_id="รหัส Workflow / Workflow ID")
    @rate_limit_check("command")
    async def flow_export(self, interaction: discord.Interaction, workflow_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        raw = blueprints.export_workflow_json(wf).encode("utf-8")
        await interaction.followup.send(
            content=f"📤 Portable blueprint for Workflow **#{wf.workflow_id}** (`{wf.name}` — guild IDs stripped):",
            file=discord.File(io.BytesIO(raw), filename=f"workflow_{wf.workflow_id}.flow.json"),
            ephemeral=True,
        )

    @flow_group.command(name="import", description="📥 นำเข้าไฟล์ .flow.json พร้อม Remap อัตโนมัติ / Import a .flow.json file")
    @app_commands.describe(
        file="ไฟล์ .flow.json / Portable .flow.json attachment",
        channel="ห้องที่จะใช้แทนห้องเดิม (ถ้ามี) / Optional channel remap",
        project_id="รหัสโปรเจกต์ใหม่ (ถ้ามี) / Optional project ID remap",
    )
    @rate_limit_check("command")
    async def flow_import(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        channel: Optional[discord.TextChannel] = None,
        project_id: Optional[int] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        if file.size > 512_000:
            await interaction.followup.send("❌ File exceeds 512KB limit.", ephemeral=True)
            return
        try:
            raw_text = (await file.read()).decode("utf-8")
            is_admin = self._is_guild_admin(interaction)
            parsed = blueprints.parse_imported_flow_json(
                raw_text,
                guild_id=gid,
                owner_id=uid,
                channel_remap=str(channel.id) if channel else None,
                project_remap=project_id,
                allow_role_mutations=is_admin,
            )
            if not is_admin:
                parsed.manifest.allow_role_mutations = False
                parsed.manifest.allowed_roles = []
                parsed.manifest.allow_economy_rewards = False
            saved = await nf_store.create_workflow(
                guild_id=gid,
                owner_id=uid,
                name=parsed.name,
                description=parsed.description,
                nodes=parsed.nodes,
                edges=parsed.edges,
                manifest=parsed.manifest,
                priority_tier=parsed.priority_tier,
                business_hours_only=parsed.business_hours_only,
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ Import failed: {exc}", ephemeral=True)
            return
        await interaction.followup.send(
            f"📥 Imported Workflow **#{saved.workflow_id}** (`{saved.name}`, {len(saved.nodes)} nodes) as `draft`. Activate with `/flow toggle`!",
            ephemeral=True,
        )

    @flow_group.command(name="publish-trigger", description="🖱️ ปักหมุดแผงปุ่ม/ฟอร์ม Modal ทริกเกอร์ลงห้องแชท / Publish persistent trigger panel")
    @app_commands.describe(
        workflow_id="รหัส Workflow / Workflow ID",
        panel_type="button (กดปุ่มรันเลย) หรือ form (เปิด Modal) / Trigger panel mode",
        title="หัวข้อแผงทริกเกอร์ / Panel embed title",
        button_label="ข้อความบนปุ่ม / Trigger button label",
    )
    @app_commands.choices(
        panel_type=[
            app_commands.Choice(name="🖱️ Button Trigger", value="button"),
            app_commands.Choice(name="📝 Modal Form Trigger", value="form"),
        ]
    )
    @rate_limit_check("command")
    async def flow_publish_trigger(
        self,
        interaction: discord.Interaction,
        workflow_id: int,
        panel_type: str = "form",
        title: str = "⚡ Trigger Workflow",
        button_label: str = "🐛 Submit / Run",
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf or not interaction.channel or not hasattr(interaction.channel, "send"):
            return

        view = nf_views.PersistentPanelTriggerView(
            workflow_id=wf.workflow_id, panel_type=panel_type, button_label=button_label
        )
        emb = discord.Embed(
            title=title[:256],
            description=f"{wf.description or 'Click the button below to trigger this automated workflow.'}\n\n`Workflow #{wf.workflow_id}`",
            color=0x5865F2,
        )
        msg = await interaction.channel.send(embed=emb, view=view)
        await nf_store.save_trigger_panel(
            workflow_id=wf.workflow_id,
            guild_id=gid,
            channel_id=str(interaction.channel_id),
            message_id=str(msg.id),
            panel_type=panel_type,
            title=title,
            button_label=button_label,
            fields=[],
            created_by=uid,
        )
        await interaction.followup.send(f"✅ Published persistent `{panel_type}` trigger panel for Workflow **#{wf.workflow_id}**!", ephemeral=True)

    @flow_group.command(name="stats", description="🔥 ดู Telemetry P50/P95 และภาพ Bottleneck Heatmap PNG / Workflow telemetry & heatmap")
    @app_commands.describe(workflow_id="รหัส Workflow / Workflow ID")
    @rate_limit_check("command")
    async def flow_stats(self, interaction: discord.Interaction, workflow_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        tel = math_nodes.flow_telemetry.snapshot(wf.workflow_id)
        png = await asyncio.to_thread(
            renderer.render_workflow_dag_png, wf, telemetry=tel,
            title_override=f"Bottleneck Heatmap #{wf.workflow_id}: {wf.name}",
        )
        lines = [
            f"• `{nid}` — P50 `{s.p50_ms}ms` / P95 `{s.p95_ms}ms` / Max `{s.max_ms}ms` (`{s.runs}` runs, `{s.errors}` err)"
            for nid, s in sorted(tel.items(), key=lambda kv: -kv[1].p95_ms)[:10]
        ]
        emb = discord.Embed(
            title=f"🔥 Telemetry & Bottleneck Heatmap — #{wf.workflow_id}",
            description="\n".join(lines)[:4096] or "No live node timings captured in current process yet.",
            color=0xE67E22,
        )
        emb.set_image(url="attachment://flow_heatmap.png")
        await interaction.followup.send(embed=emb, file=discord.File(png, filename="flow_heatmap.png"), ephemeral=True)

    @flow_group.command(name="pin", description="📌 ปักหมุด Payload เป็น Mock Fixture สำหรับ Regression Test / Pin mock fixture data")
    @app_commands.describe(
        workflow_id="รหัส Workflow / Workflow ID",
        payload_json="JSON Payload ที่จะปักหมุด (หรือระบุ run_id แทน) / Fixture payload JSON",
        run_id="ดึง Input จาก Run ย้อนหลังมาปักหมุด / Optional past run ID to pin",
        name="ชื่อ Fixture (ค่าเริ่มต้น default) / Fixture name",
    )
    @rate_limit_check("command")
    async def flow_pin(
        self,
        interaction: discord.Interaction,
        workflow_id: int,
        payload_json: Optional[str] = None,
        run_id: Optional[int] = None,
        name: str = "default",
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        items = None
        if run_id is not None:
            r = await nf_store.get_run_record(run_id)
            if r and int(r.get("workflow_id") or 0) != wf.workflow_id:
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
            if r and r.get("input_json"):
                raw = r["input_json"]
                items = json.loads(raw) if isinstance(raw, str) else list(raw)
        elif payload_json:
            try:
                parsed = json.loads(payload_json)
                items = parsed if isinstance(parsed, list) else [parsed]
            except Exception as exc:
                await interaction.followup.send(f"❌ Invalid payload_json: {exc}", ephemeral=True)
                return
        if not items:
            await interaction.followup.send("❌ Provide either `payload_json` or a valid `run_id`.", ephemeral=True)
            return
        await nf_store.upsert_pin_fixture(workflow_id=wf.workflow_id, name=name, payload_items=items, actor_id=uid)
        await interaction.followup.send(f"📌 Pinned fixture `{name}` (`{len(items)}` item(s)) on Workflow **#{wf.workflow_id}**.", ephemeral=True)

    @flow_group.command(name="assert", description="✅ รันชุดทดสอบ Regression Assertion บน Pin Fixture / Add & run workflow assertions")
    @app_commands.describe(
        workflow_id="รหัส Workflow / Workflow ID",
        expression="นิพจน์ Assertion เช่น $json.priority >= 5 / Sandbox boolean expression",
        fixture_name="ชื่อ Fixture (ค่าเริ่มต้น default) / Pinned fixture name",
    )
    @rate_limit_check("command")
    async def flow_assert(
        self,
        interaction: discord.Interaction,
        workflow_id: int,
        expression: Optional[str] = None,
        fixture_name: str = "default",
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        wf = await self._require_workflow_access(interaction, workflow_id, lang)
        if not wf:
            return
        fix = await nf_store.get_pin_fixture(wf.workflow_id, fixture_name)
        if not fix:
            await interaction.followup.send(f"❌ Fixture `{fixture_name}` not found. Pin one first with `/flow pin`.", ephemeral=True)
            return
        raw_p = fix["payload_json"]
        items = json.loads(raw_p) if isinstance(raw_p, str) else list(raw_p or [{}])
        raw_a = fix.get("assertions_json")
        assertions = json.loads(raw_a) if isinstance(raw_a, str) else list(raw_a or [])
        if expression:
            assertions.append({"expr": expression.strip()})
            await nf_store.upsert_pin_fixture(
                workflow_id=wf.workflow_id, name=fixture_name, payload_items=items, assertions=assertions, actor_id=uid
            )
        res = await nf_engine.execute_workflow(wf, items=items, bot=self.bot, trigger_type="regression_assert", dry_run=True, assertions=assertions)
        passed = sum(1 for a in res.assertion_results if a["passed"])
        lines = [
            f"{'✅' if a['passed'] else '❌'} `{a['expr']}`" + (f" ({a['error']})" if a.get("error") else "")
            for a in res.assertion_results
        ]
        emb = discord.Embed(
            title=f"✅ Regression Suite — WF #{wf.workflow_id} ({passed}/{len(res.assertion_results)} passed)",
            description="\n".join(lines)[:4096] or "No assertions yet. Pass `expression` to add one.",
            color=0x57F287 if passed == len(res.assertion_results) else 0xED4245,
        )
        await interaction.followup.send(embed=emb, ephemeral=True)

    @flow_group.command(name="quick", description="✨ สร้าง DAG จากประโยคภาษาไทย/อังกฤษทันที (0% LLM) / Synthesize DAG from text")
    @app_commands.describe(
        spec="เช่น เมื่อ task:p7 -> ถ้า overdue > 2h -> แจ้ง #ops + รอ approve @Lead -> assign hungarian",
        name="ชื่อ Workflow (ไม่บังคับ) / Optional workflow name",
        activate="เปิดใช้งานทันทีหรือไม่ / Activate immediately",
    )
    @rate_limit_check("command")
    async def flow_quick(
        self, interaction: discord.Interaction, spec: str, name: Optional[str] = None, activate: bool = False
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        try:
            synth = blueprints.synthesize_dag_from_text(spec, guild_id=gid, owner_id=uid, name=name)
            saved = await nf_store.create_workflow(
                guild_id=gid,
                owner_id=uid,
                name=synth.name,
                description=synth.description,
                nodes=synth.nodes,
                edges=synth.edges,
                manifest=synth.manifest,
                status="active" if activate else "draft",
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        png = await asyncio.to_thread(renderer.render_workflow_dag_png, saved)
        emb = discord.Embed(
            title=f"✨ Synthesized Workflow #{saved.workflow_id}: {saved.name}",
            description=f"**Nodes:** `{len(saved.nodes)}` · **Edges:** `{len(saved.edges)}` · **Status:** `{saved.status.upper()}`",
            color=0x57F287,
        )
        emb.set_image(url="attachment://quick_dag.png")
        await interaction.followup.send(embed=emb, file=discord.File(png, filename="quick_dag.png"), ephemeral=True)

    @flow_group.command(name="autopilot", description="🤖 แผงควบคุมอัตโนมัติ 24/7 แบบ Zero-CLI (เปิด/ปิดแพ็ก & Self-Heal) / 24/7 Autopilot panel")
    @rate_limit_check("command")
    async def flow_autopilot(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        if not gid or not self._is_guild_admin(interaction):
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        wfs = await nf_store.list_workflows(gid, limit=100)
        active_keys = {w.autopilot_key for w in wfs if w.autopilot_key and w.status == "active"}
        pending_dlq = await nf_store.list_pending_dlq(gid, limit=50)
        autopilots = [bp for bp in blueprints.BUILT_IN_BLUEPRINTS if bp.is_autopilot]
        lines = [
            f"{'🟢' if bp.key in active_keys else '⚪'} {bp.emoji} **{bp.name}**\n   ╰ {bp.description_th if lang == 'th' else bp.description_en}"
            for bp in autopilots
        ]
        emb = discord.Embed(
            title=t("flow_autopilot_title", lang)[:256],
            description=(
                f"🤖 **24/7 Zero-CLI Autonomous Runtime:** `ONLINE` (Cron 60s · Resume 30s · Queue 15s · Watchdog 5m)\n"
                f"📥 **Pending DLQ:** `{len(pending_dlq)}` · **Active Autopilots:** `{len(active_keys)}/{len(autopilots)}`\n\n"
                + "\n".join(lines)
            )[:4096],
            color=0x5865F2,
        )
        view = nf_views.AutopilotControlView(guild_id=gid, owner_id=uid, active_keys=active_keys, lang=lang)
        await interaction.followup.send(embed=emb, view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(NativeFlowCog(bot))
