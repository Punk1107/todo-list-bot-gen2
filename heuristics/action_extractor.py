"""
heuristics/action_extractor.py — Pure Python Message Action-Item Extractor (Gen 6.0 Feature 14)

Powers the Discord Message Context Menu "Extract Action Items":
  - Recognizes bullets (-, •, *, 1., ☐, [ ]) and TH/EN action verbs
  - Extracts <@user_id> mentions as assignee hints
  - Parses embedded time/date expressions via utils.helpers.parse_deadline
  - Provides interactive ActionItemsConfirmView for multi-select task creation
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Optional

import discord
from discord import ui

from core.database import db
from core.security import validator
from heuristics.quick_parser import _parse_shorthand_date
from locales.i18n import t

log = logging.getLogger(__name__)

_BULLET_RE = re.compile(r"^\s*(?:[-•*–—]|\[[ xX]?\]|☐|☑️|\d+[.)])\s+(.+)$")
_MENTION_RE = re.compile(r"<@!?(\d{15,22})>")
_DATE_HINT_RE = re.compile(
    r"(?:by|before|due|ภายใน|ก่อน|ส่ง)?\s*"
    r"("
    r"\d{4}-\d{2}-\d{2}(?:\s+\d{1,2}:\d{2})?"
    r"|\d{1,2}/\d{1,2}/\d{2,4}(?:\s+\d{1,2}:\d{2})?"
    r"|(?:today|tomorrow|mon|monday|tue|tuesday|wed|wednesday|thu|thursday|fri|friday|sat|saturday|sun|sunday|วันนี้|พรุ่งนี้|มะรืน|จันทร์|อังคาร|พุธ|พฤหัส|ศุกร์|เสาร์|อาทิตย์)(?:\s+\d{1,2}:\d{2})?"
    r")",
    re.IGNORECASE,
)

_ACTION_PREFIX_RE = re.compile(
    r"^(?:todo|action(?:\s*item)?|task|next\s*step|please|pls|fix|update|review|deploy|"
    r"send|prepare|check|create|build|write|refactor|implement|test|verify|follow\s*up|"
    r"ต้อง|ช่วย|ฝาก|แก้|แก้ไข|ทำ|ส่ง|ตรวจ|ตรวจสอบ|อัปเดต|เตรียม|นัด|เพิ่ม|สรุป)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExtractedActionItem:
    """Single candidate action item extracted from a Discord chat message."""

    title:        str
    deadline:     Optional[datetime] = None
    deadline_raw: Optional[str] = None
    assignee_ids: list[str] = field(default_factory=list)
    priority:     int = 3


def extract_action_items(
    content: str,
    *,
    tz_name: str = "Asia/Bangkok",
    now: Optional[datetime] = None,
    max_items: int = 10,
) -> list[ExtractedActionItem]:
    """
    Extract candidate action items from a chat message using deterministic
    Pure Python heuristics (bullets, TH/EN action verbs, @mentions, dates).
    """
    if not content or not content.strip():
        return []

    items: list[ExtractedActionItem] = []
    seen_titles: set[str] = set()

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or len(line) < 3:
            continue

        is_bullet = False
        m_bul = _BULLET_RE.match(line)
        if m_bul:
            is_bullet = True
            line = m_bul.group(1).strip()

        has_mention = bool(_MENTION_RE.search(line))
        has_action_verb = bool(_ACTION_PREFIX_RE.search(line))

        # Keep line if it's a bullet, starts with an action verb, or assigns someone with a verb/date
        if not (is_bullet or has_action_verb or has_mention):
            continue

        assignees = list(dict.fromkeys(_MENTION_RE.findall(line)))
        cleaned = _MENTION_RE.sub("", line).strip()
        cleaned = re.sub(r"^(?:todo|action(?:\s*item)?|task)\s*[:：-]\s*", "", cleaned, flags=re.IGNORECASE).strip()

        # Extract embedded deadline hint if present
        dl_dt: Optional[datetime] = None
        dl_raw: Optional[str] = None
        m_date = _DATE_HINT_RE.search(cleaned)
        if m_date:
            cand = m_date.group(1).strip()
            parsed = _parse_shorthand_date(cand, tz_name, now=now)
            if parsed is not None:
                dl_dt = parsed
                dl_raw = cand

        # Infer priority from urgency words
        prio = 3
        lower_c = cleaned.lower()
        if any(w in lower_c for w in ("urgent", "asap", "critical", "ด่วนมาก", "เร่งด่วน", "p6", "p7")):
            prio = 6
        elif any(w in lower_c for w in ("important", "ด่วน", "สำคัญ", "today", "วันนี้")):
            prio = 5

        title = validator.sanitize(re.sub(r"\s+", " ", cleaned).strip(" -:,;"), max_length=140)
        if not title or len(title) < 2:
            continue
        key = title.lower()
        if key in seen_titles:
            continue
        seen_titles.add(key)

        items.append(
            ExtractedActionItem(
                title=title,
                deadline=dl_dt,
                deadline_raw=dl_raw,
                assignee_ids=assignees,
                priority=prio,
            )
        )
        if len(items) >= max_items:
            break

    # Fallback: if no structured lines matched, treat concise whole message as 1 candidate
    if not items:
        fallback_title = validator.sanitize(re.sub(r"\s+", " ", content).strip(), max_length=140)
        if fallback_title:
            assignees = list(dict.fromkeys(_MENTION_RE.findall(content)))
            items.append(ExtractedActionItem(title=fallback_title, assignee_ids=assignees, priority=3))

    return items


# ─────────────────────────────────────────────────────────────────────────────
# Interactive Multi-Select Confirmation View
# ─────────────────────────────────────────────────────────────────────────────

class _ActionItemSelect(ui.Select):
    def __init__(self, view: "ActionItemsConfirmView") -> None:
        self.parent_view = view
        options = []
        for idx, item in enumerate(view.items[:10]):
            dl_txt = f" · 📅 {item.deadline_raw}" if item.deadline_raw else ""
            options.append(
                discord.SelectOption(
                    label=item.title[:95],
                    value=str(idx),
                    description=f"P{item.priority}{dl_txt}"[:100],
                    default=(idx in view.selected_indices),
                )
            )
        super().__init__(
            placeholder="Select action items to create as tasks...",
            min_values=1,
            max_values=len(options),
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.parent_view.uid:
            await interaction.response.send_message(t("permission_denied", self.parent_view.lang), ephemeral=True)
            return
        self.parent_view.selected_indices = {int(v) for v in self.values}
        await interaction.response.defer()


class ActionItemsConfirmView(ui.View):
    """Multi-select confirmation View for Message Context Menu 'Extract Action Items'."""

    def __init__(
        self,
        items: list[ExtractedActionItem],
        uid: str,
        lang: str,
        source_url: str = "",
        guild_id: Optional[str] = None,
    ) -> None:
        super().__init__(timeout=180)
        self.items = items[:10]
        self.uid = uid
        self.lang = lang
        self.source_url = source_url
        self.guild_id = guild_id
        self.selected_indices: set[int] = set(range(len(self.items)))
        self.add_item(_ActionItemSelect(self))

    @ui.button(label="✅ Create Selected Tasks", style=discord.ButtonStyle.success, row=1)
    async def create_selected(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        if not self.selected_indices:
            await interaction.response.send_message("❌ Select at least one item.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        default_dl = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        created: list[tuple[int, str]] = []

        for idx in sorted(self.selected_indices):
            if idx < 0 or idx >= len(self.items):
                continue
            item = self.items[idx]
            dl_iso = item.deadline.isoformat() if item.deadline else default_dl
            desc = f"{t('context_source_message', self.lang)}: {self.source_url}" if self.source_url else None
            row = await db.afetchone(
                """INSERT INTO tasks
                       (task, deadline, priority, description, source_message_url, owner_id, guild_id, is_private)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, TRUE)
                   RETURNING task_id""",
                (item.title, dl_iso, item.priority, desc, self.source_url or None, self.uid, self.guild_id),
            )
            if row:
                tid = int(row["task_id"])
                created.append((tid, item.title))
                await db.alog_action(self.uid, "task_created", str(tid), item.title)

        db.invalidate_stats(self.uid)
        db.query_cache.invalidate_table("tasks")
        self.stop()

        lines = [f"• `#{tid}` **{title[:60]}**" for tid, title in created]
        embed = discord.Embed(
            title=f"✅ {t('extract_created_title', self.lang, count=len(created))}",
            description="\n".join(lines) or "—",
            color=0x57F287,
        )
        await interaction.edit_original_response(embed=embed, view=None)

    @ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
    async def cancel(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(content=t("cancel", self.lang), embed=None, view=None)
