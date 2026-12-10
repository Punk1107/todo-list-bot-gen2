"""
task_import/markdown_io.py — Markdown Checklist & Outline Bulk Import / Export
(Gen 6.0 Feature 59).

Supports:
  - Import: `- [ ] Task !p5 #tag` with nested indented `- [ ] Subtask` / `- [x] Done subtask`
  - Export: GitHub-Flavored Markdown checklists with priority/tags and indented subtasks
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

_CHECKBOX_RE = re.compile(r"^([ \t]*)[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
_PRIO_TOKEN_RE = re.compile(r"(?:^|\s)!p([0-7])\b", re.IGNORECASE)
_TAG_TOKEN_RE = re.compile(r"(?:^|\s)#([A-Za-z0-9_\-\u0E00-\u0E7F]{1,32})")


def _indent_width(ws: str) -> int:
    return len(ws.replace("\t", "    "))


def _extract_inline_meta(raw_text: str) -> tuple[str, int, str]:
    """Extract optional `!p0..7` and `#tags` tokens from a Markdown checklist line."""
    prio = 0
    pm = _PRIO_TOKEN_RE.search(raw_text)
    if pm:
        prio = int(pm.group(1))
        raw_text = _PRIO_TOKEN_RE.sub("", raw_text)

    tags: list[str] = []
    for tm in _TAG_TOKEN_RE.finditer(raw_text):
        tag = tm.group(1).strip()
        if tag and tag.lower() not in {t.lower() for t in tags}:
            tags.append(tag)
    if tags:
        raw_text = _TAG_TOKEN_RE.sub("", raw_text)

    clean_title = " ".join(raw_text.split()).strip()
    return clean_title, prio, ",".join(tags)


def parse_markdown_records(text: str, *, max_tasks: int = 500) -> list[dict[str, Any]]:
    """
    Parse GitHub-Flavored Markdown checklists into task_import record dicts.
    Indented checklist lines beneath a root task are attached as ``subtasks``
    (list of ``(item_text, is_done)`` tuples) for insertion into `task_checklists`.
    """
    records: list[dict[str, Any]] = []
    root_indent: Optional[int] = None
    in_fence = False

    for line in (text or "").splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _CHECKBOX_RE.match(line)
        if not m:
            continue

        indent = _indent_width(m.group(1))
        checked = m.group(2).lower() == "x"
        body = m.group(3).strip()
        if not body:
            continue

        if root_indent is None or indent <= root_indent:
            root_indent = indent
            title, prio, tags = _extract_inline_meta(body)
            if not title:
                continue
            records.append(
                {
                    "task": title[:200],
                    "deadline": "",
                    "priority": prio,
                    "status": "Completed" if checked else "Pending",
                    "recurring": "",
                    "tags": tags[:200],
                    "description": "",
                    "is_pinned": False,
                    "subtasks": [],
                }
            )
            if len(records) >= max_tasks:
                break
        elif records:
            # Nested checklist item under the most recent root task
            sub_list = records[-1]["subtasks"]
            if len(sub_list) < 30:
                sub_list.append((body[:200], checked))

    return records


def export_tasks_to_markdown(
    tasks: Sequence[Mapping[str, Any]],
    checklists_by_task: Optional[Mapping[int, Sequence[Mapping[str, Any]]]] = None,
    *,
    header: str = "To-Do List Export",
) -> str:
    """Export tasks and their nested checklists to GitHub-Flavored Markdown Checklist format."""
    lines = [f"# {header}", ""]
    ck_map = checklists_by_task or {}

    for row in tasks:
        tid = row.get("task_id")
        title = str(row.get("task") or "Untitled").replace("\n", " ").strip()
        done = str(row.get("status") or "Pending") == "Completed"
        box = "x" if done else " "
        prio = int(row.get("priority") or 0)
        prio_part = f" !p{prio}" if prio > 0 else ""

        tags_raw = str(row.get("tags") or "").strip()
        tag_tokens = [
            f"#{tg.strip().lstrip('#')}"
            for tg in tags_raw.split(",")
            if tg.strip()
        ]
        tags_part = (" " + " ".join(tag_tokens)) if tag_tokens else ""

        lines.append(f"- [{box}] {title}{prio_part}{tags_part}")

        if tid is not None and int(tid) in ck_map:
            for item in ck_map[int(tid)]:
                item_text = str(item.get("title") or item.get("item_text") or item.get("text") or "").replace("\n", " ").strip()
                if not item_text:
                    continue
                item_box = "x" if bool(item.get("is_done") or item.get("is_completed")) else " "
                lines.append(f"  - [{item_box}] {item_text}")

    lines.append("")
    return "\n".join(lines)
