# 📝 To-Do List Discord Bot Gen 5.0

### Enterprise-Grade Discord Productivity, Agile Project Management & Collaboration Platform

> Powered by **Supabase PostgreSQL (Schema v48 · 60 Tables)**, **32 Loaded Extensions**, **189 CommandTree Items + Reaction Triggers (190 in `/help`)**, **Pure-Python Pillow Charts & 48kHz PCM Voice Chimes**, **9-Language NLP Date Engine**, **LRU Caching**, **Optional Row Level Security (RLS)**, **Supabase Realtime CDC**, and **Deno Edge Analytics** — engineered for agile teams and power users who demand speed, safety, and zero-drift reliability.

---

![Python](https://img.shields.io/badge/Python-3.11%20%E2%80%93%203.14-blue?logo=python&logoColor=white)
![discord.py](https://img.shields.io/badge/discord.py-2.4%2B-5865F2?logo=discord&logoColor=white)
![Supabase](https://img.shields.io/badge/Supabase-PostgreSQL%20v48-3ECF8E?logo=supabase&logoColor=white)
![Extensions](https://img.shields.io/badge/Extensions-32%20Loaded-purple)
![Commands](https://img.shields.io/badge/Commands-189%20%2B%20Reactions-informational)
![Languages](https://img.shields.io/badge/Languages-9%20Supported-orange)
![Themes](https://img.shields.io/badge/Themes-10%20Presets%20%2B%20Custom-pink)
![Tests](https://img.shields.io/badge/Tests-59%20Modules%20(781%2B%20Passing)-brightgreen)
![License](https://img.shields.io/badge/License-MIT-yellow)

---

## 📑 Table of Contents

1. [✨ What's New in Gen 5.0](#-whats-new-in-gen-50)
2. [🏛️ System Architecture & 32 Loaded Extensions](#-system-architecture--32-loaded-extensions)
3. [🌐 9-Language Support, Smart Date Engine & Personalization](#-9-language-support-smart-date-engine--personalization)
4. [📖 Complete Command Directory (189 Tree Items + Reactions)](#-complete-command-directory-189-tree-items--reactions)
   - [1. Personal Tasks, Context Menu & Reactions (16)](#1-personal-tasks-context-menu--reactions-16)
   - [2. Organization, Templates, Checklists & Custom Fields (25)](#2-organization-templates-checklists--custom-fields-25)
   - [3. Team Collaboration, Assignments, Workload & Federation (40)](#3-team-collaboration-assignments-workload--federation-40)
   - [4. Agile, Scrum, Epics, Roadmaps, Poker & Standup (22)](#4-agile-scrum-epics-roadmaps-poker--standup-22)
   - [5. Focus Rooms, Time Tracking, Day Planner & Calendar (17)](#5-focus-rooms-time-tracking-day-planner--calendar-17)
   - [6. Search (FTS + Boolean), Recommendations & Analytics (9)](#6-search-fts--boolean-recommendations--analytics-9)
   - [7. No-Code Automation, Escalation, Routines & SLA (12)](#7-no-code-automation-escalation-routines--sla-12)
   - [8. Gamification 2.0: RPG, Quests, Kudos, Streaks & Vacation (15)](#8-gamification-20-rpg-quests-kudos-streaks--vacation-15)
   - [9. Wiki Docs, Changelogs, Attachments, Diff, Backup & Recovery (15)](#9-wiki-docs-changelogs-attachments-diff-backup--recovery-15)
   - [10. Settings, Themes, Help, GDPR Privacy & Monitoring (19)](#10-settings-themes-help-gdpr-privacy--monitoring-19)
5. [🎛️ Interactive UI, Visual Charts & Defensive Design](#-interactive-ui-visual-charts--defensive-design)
6. [⚡ Performance, Caching & Scalability](#-performance-caching--scalability)
7. [🔄 Background Automation, Schedulers (12 Loops) & Listeners](#-background-automation-schedulers-12-loops--listeners)
8. [🛡️ Security, RBAC, GDPR & Row Level Security (RLS)](#-security-rbac-gdpr--row-level-security-rls)
9. [🐘 Database Schema History (Auto-Migrations v1 ➔ v48)](#-database-schema-history-auto-migrations-v1--v48)
10. [🌩️ Supabase Realtime, Storage & Edge Functions](#-supabase-realtime-storage--edge-functions)
11. [📅 Private Calendar Feeds & Async Webserver](#-private-calendar-feeds--async-webserver)
12. [🚀 Installation & Deployment Guide](#-installation--deployment-guide)
13. [⚙️ Environment Variables Reference](#-environment-variables-reference)
14. [🧪 Test Suite & Quality Assurance (59 Test Modules)](#-test-suite--quality-assurance-59-test-modules)
15. [📂 Project File Structure Tree](#-project-file-structure-tree)

---

## ✨ What's New in Gen 5.0

**Gen 5.0** evolves the platform into a complete, self-contained **Discord-native Agile Project Management, Automation, Knowledge & Productivity Suite** — adding **15 new Gen 5.0 extensions**, pure-Python graphics/audio rendering (zero external chart API or FFmpeg dependency for core visuals/chimes), and multi-phase database/cache/security hardening.

| Feature Area | Gen 1 / 2 | Gen 3.0 | Gen 4.0 | **Gen 5.0 (Current Production)** |
|---|---|---|---|---|
| **Database & Schema** | SQLite (v1–v7) | PostgreSQL v23 | PostgreSQL v44 | **PostgreSQL Schema v48** (48 auto-migrations, **60 tables**, partial/unique hot-path indexes & index deduplication) |
| **Extension Architecture** | Monolithic / 6 Cogs | 14 Cogs | 17 Cogs | **32 Loaded Extensions** (3 Core + 14 Gen 2–4 + **15 Gen 5.0 Cogs**) |
| **Command Surface** | Basic slash | ~50 commands | ~85 commands | **189 CommandTree Items** (188 leaf slash + 1 Context Menu) + **Reaction Triggers** = **190 in zero-drift `/help`** |
| **Agile & Roadmaps** | None | None | Kanban only | **Scrum Sprints, Story Points, Epics, Planning Poker, Retrospectives, CPM Critical Path, Gantt (ASCII/PNG) & Milestone Roadmaps** |
| **Time, Capacity & Budget** | None | Pomodoro only | Pomodoro only | **Manual Logs, Live Stopwatch (`/time timer`), Timesheets, Estimation Variance, Burnout Shield (`/workload`), Project Budgets & Rates** |
| **Automation & SLA** | Reminders only | Recurring rules | Event routines | **No-Code ECA Rules (`/automation`), 2-Level Overdue Escalations, Project SLA Policies & Breach Tracking (`/sla`)** |
| **Smart Heuristics & Planning** | Basic search | PostgreSQL FTS | Eisenhower Matrix | **Levenshtein + Trigram Duplicate Guard (`heuristics/dedup.py`), Boolean Search Parser (`AND/OR/NOT`), AI-Free `/dayplan` Time-Blocker** |
| **Discord Native Ecosystem** | Slash only | Threads | Context Menu, `/bulk` | **Virtual Voice Focus Rooms + Zero-FFmpeg PCM Chimes, Async Daily Standups, `📌/📝/✅` Reactions, Forum Kanban & Scheduled Events Sync** |
| **Gamification** | None | Streaks & Badges | Leaderboards | **Gamification 2.0**: RPG Levels/EXP (`/level`, `/rpg`), Vacation Mode & Freeze Tokens (`/vacation`), 365-Day Heatmap PNG, Co-op Quests & Peer Kudos |
| **Knowledge & Releases** | None | Comments | Audit Trail | **Markdown Wiki Docs with FTS (`/doc`), Git-Style Revision Diff & Rollback (`/history diff`), Dynamic JSONB Custom Fields (`/field`), Semantic `/changelog`** |
| **Scale, Privacy & Portability** | CSV export | CSV/JSON import | Offline HTML, Recycle Bin | **Cross-Guild Federation (`/federation`), Multi-Assignees & All-Sign-Off (`/assign`), Smart Janitor (`/admin janitor`), GDPR Erasure (`/privacy`), `.zip` Full Backup** |
| **Personalization & UX** | Static Blurple | 9 Languages | 10 Preset Themes | **10 Presets + Custom Hex Themes (`/theme create`), Guild Branding (`/theme guild`), Mobile Compact Mode (`/settings display`), Dynamic Template Variables & DoD Templates** |
| **Caching & Schedulers** | FIFO / 4 loops | Basic cache | LRU (24 tables) / 8 loops | **True LRU across all 60 `_KNOWN_TABLES`**, Heartbeat-Write Bypass, Bounded `BulkWriter` (500ms/50 chunks), **12 `@tasks.loop` Schedulers** |
| **Automated QA** | Minimal | ~264 tests | 18 suites | **59 Test Modules (781 test cases, 126 subtests passed)** on Python 3.11 & 3.14 CI |

---

### 🌟 Key Gen 5.0 Pillar Highlights

```text
 🏉 Agile, CPM & Visual Charts        ⏱️ Time, Burnout Shield & DayPlan    ⚡ ECA Automation & SLA Engine
 ┌──────────────────────────────┐     ┌──────────────────────────────┐     ┌──────────────────────────────┐
 │ • Sprints, Epics & Poker     │     │ • Live Stopwatch & Timesheet │     │ • No-Code ECA Workflow Rules │
 │ • Burndown / CFD / Velocity  │     │ • Project Budgets & Rates    │     │ • 2-Level Overdue Escalation │
 │ • SQL Critical Path (CPM)    │     │ • Capacity & Burnout Shield  │     │ • P4–P7 SLA Breach Tracking  │
 │ • ASCII & Pillow PNG Gantt   │     │ • AI-Free /dayplan Optimizer │     │ • 5-Min Background Monitor   │
 └──────────────────────────────┘     └──────────────────────────────┘     └──────────────────────────────┘
 🎙️ Native Discord Ecosystem          ⚔️ Gamification 2.0 & Community      🌐 Enterprise Scale & Privacy
 ┌──────────────────────────────┐     ┌──────────────────────────────┐     ┌──────────────────────────────┐
 │ • Voice Focus + PCM Chimes   │     │ • RPG Levels, Titles & EXP   │     │ • Cross-Guild Federation     │
 │ • Async Daily Standups       │     │ • Vacation & Freeze Tokens   │     │ • Multi-Assign & All-Signoff │
 │ • 📌/📝/✅ Reaction Triggers │     │ • 365-Day Heatmap PNG        │     │ • Wiki Docs, Diff & Fields   │
 │ • Forum Kanban & Events Sync │     │ • Co-op Quests & Peer Kudos  │     │ • GDPR Erasure & .zip Backup │
 └──────────────────────────────┘     └──────────────────────────────┘     └──────────────────────────────┘
```

---

## 🏛️ System Architecture & 32 Loaded Extensions

The application runs on an asynchronous, decoupled event-driven architecture powered by Python 3.11–3.14, `discord.py` 2.4+, `asyncpg`, `aiohttp`, and `Pillow` (with optional `uvloop` on Linux/macOS).

```mermaid
flowchart TD
    subgraph Discord_Gateway ["🌐 Discord Gateway, Voice & Interactions"]
        DISCORD["Slash Commands (188 Leaves)"]
        CTX_MENU["🖱️ Message Context Menu ('Add to To-Do')"]
        REACT["⚡ Reaction Triggers (📌 / 📝 / ✅)"]
        VOICE_FORUM["🎙️ Voice Channels · 🧵 Threads · 📌 Forums · 📅 Events"]
    end

    subgraph Bot_Core ["🤖 Bot Core Layer (main.py)"]
        LOADER["🧩 Extension Loader\n32 Loaded Cogs (3 Core + 29 Feature)"]
        SECURITY["🛡️ Security & Rate Limiter\ncore/security.py"]
        THEME["🎨 Theme & Help Engine\ncore/theme.py · handlers/help_registry.py"]
        WEBSERVER["🌐 Async aiohttp Webserver\n/ · /health · /ready · /metrics · /calendar.ics"]
    end

    subgraph Extensions ["📦 32 Modular Extensions"]
        direction TB
        G_CORE["Core & Personal Tasks (6)\ntasks_cog · settings_cog · reminders_cog\nmonitoring_cog · recovery · organization"]
        G_COLLAB["Collaboration & Enterprise (5)\ncollaboration · federation · assignments\nstandup · privacy"]
        G_AGILE["Agile, Planning & Analytics (6)\nagile · cpm_roadmap · time_tracking\nday_planner · analytics · search_recommendation"]
        G_AUTO["Automation & Native Flows (5)\nautomation · routine_workflows · focus\ndiscord_native.bulk · discord_native.reaction"]
        G_GAME["Gamification 2.0 (3)\ngamification · quests · kudos"]
        G_KNOW["Knowledge, Files & Sync (7)\nknowledge_base · custom_fields · changelog\nhistory_reporting · storage · calendar_feed · task_import"]
    end

    subgraph Engines ["⚙️ Support Engines & Workers"]
        VIZ["📊 Pure-Python Visualization & Audio\nvisualization/ (Pillow PNG) · focus/audio_synth.py"]
        HEUR["🧠 Heuristics & Parsers\nheuristics/dedup.py · boolean_parser.py · recurrence/"]
        LOOPS["🔄 12 @tasks.loop Schedulers\n+ 4 Event Listeners"]
    end

    subgraph Data_Layer ["⚡ Data, Cache & Persistence Layer"]
        DB_MGR["core/database.py\nSchema v48 Engine (pg_advisory_lock)"]
        LRU_CACHE["🧠 True LRU Caches (OrderedDict)\nUserCache · StatsCache · QueryCache (60 Tables)"]
        BULK_WRITER["📝 Bounded BulkWriter\n500ms · 10,000 Cap · 50-Item Chunks"]
        RLS["🔒 Optional PostgreSQL RLS\nsecurity_rls/ (8 Tables · 28 Policies)"]
        REALTIME["⚡ Supabase Realtime CDC & Storage\nPhoenix WS · 1.5s Debounce · Bucket REST"]
        PG[("🐘 Supabase PostgreSQL\n60 Tables · Partial & GIN/Trigram Indexes\nAuto-Migrations v1–v48")]
    end

    DISCORD --> SECURITY
    CTX_MENU --> SECURITY
    REACT --> SECURITY
    VOICE_FORUM --> SECURITY
    SECURITY --> LOADER
    LOADER --> Extensions
    Extensions --> Engines
    Extensions --> THEME
    Extensions --> WEBSERVER
    Extensions --> DB_MGR
    Engines --> DB_MGR
    DB_MGR --> LRU_CACHE
    DB_MGR --> BULK_WRITER
    DB_MGR --> RLS
    DB_MGR --> PG
    REALTIME -. CDC Push / Storage .-> Extensions
```

### 🗂️ Module Architecture Map

| Module / Directory | Era | Responsibility | Primary Entrypoints / Services |
|---|:---:|---|---|
| [main.py](main.py) | Core | Application entrypoint, 32-cog loader (`CORE_COGS` + feature cogs), persistent view hydration, graceful shutdown | `TodoBot`, `setup_hook`, `on_ready`, `close` |
| [core/](core/database.py) | Core + G5 | Env config, **Schema v48** PostgreSQL pool & LRU caches, `BulkWriter`, SQLi/XSS validator, rate limiter, custom themes | `DatabaseManager`, `QueryCache`, `BulkWriter`, `RateLimiter`, `THEMES` |
| [handlers/](handlers/tasks_cog.py) | Core + G5 | Personal tasks, context menu, settings/themes/admin, 7 background loops, monitoring, and zero-drift `/help` registry & UI | `TasksCog`, `SettingsCog`, `RemindersCog`, `MonitoringCog`, `help_registry.py`, `help_ui.py` |
| [collaboration/](collaboration/cog.py) | Core + G5 | Shared projects (27 commands), Kanban, granular RBAC, private tasks, WIP limits, CPM/Gantt, budgets, Forum Kanban & Events sync | `CollaborationCog`, `service.py`, `forum_service.py`, `events_service.py` |
| [agile/](agile/cog.py) | **Gen 5** | Scrum sprints, story points, backlog, Burndown/CFD/Velocity, Sprint Retrospectives, Planning Poker, Epics | `AgileCog`, `service.py`, `PlanningPokerView`, `RetroBoardView` |
| [cpm_roadmap/](cpm_roadmap/cog.py) | **Gen 5** | Pure SQL Critical Path Method, ASCII & Pillow PNG Gantt renderer, Strategic Milestone Roadmaps with RAG health predictor | `CpmRoadmapCog`, `cpm_engine.py`, `gantt_renderer.py`, `roadmap_service.py` |
| [time_tracking/](time_tracking/cog.py) | **Gen 5** | Manual hour logs, live stopwatch timers, timesheets, estimation variance, team capacity & **Burnout Shield** | `TimeTrackingCog`, `service.py`, `views.py` |
| [automation/](automation/cog.py) | **Gen 5** | No-code Event-Condition-Action (ECA) rules, 2-level critical escalations, project SLA policies & 5-minute watcher loop | `AutomationCog`, `engine.py`, `escalation_and_sla_loop` |
| [day_planner/](day_planner/cog.py) | **Gen 5** | AI-free ergonomic daily time-blocker combining Eisenhower priority with focus/break/lunch windows | `DayPlannerCog`, `optimizer.py`, `DayPlanActionView` |
| [heuristics/](heuristics/dedup.py) | **Gen 5** | Pure-Python Levenshtein + Trigram (Sørensen–Dice) duplicate task detector (`>= 80%` similarity guard in `/add`) | `dedup.py` |
| [visualization/](visualization/service.py) | **Gen 5** | Pure-Python Pillow PNG & Unicode chart renderers: 365-day heatmap, Burndown, CFD, Velocity, sparklines | `heatmap_renderer.py`, `sprint_charts.py`, `sparklines.py` |
| [focus/](focus/cog.py) | G3 + **G5** | Durable Pomodoro sessions (15s loop) + **Virtual Voice Focus Rooms** (20s loop) & zero-FFmpeg 48kHz PCM chime synth | `FocusCog`, `voice_service.py`, `audio_synth.py` |
| [standup/](standup/cog.py) | **Gen 5** | Asynchronous Daily Standup modal (`Yesterday / Today / Blockers`), daily digest & scheduled prompt loop | `StandupCog`, `service.py`, `standup_schedule_loop` |
| [discord_native/](discord_native/bulk_cog.py) | G4 + **G5** | Multi-select bulk actions (`/bulk`) and one-click reaction capture (`📌`/`📝`) & completion (`✅`) listener | `BulkActionsCog`, `ReactionCog` |
| [gamification/](gamification/cog.py) | G3 + **G5** | Streaks (with 365-day heatmap), badges, leaderboards, **Productivity RPG** levels/EXP & **Vacation Mode / Freeze Tokens** | `GamificationCog`, `service.py`, `rpg.py`, `vacation.py` |
| [quests/](quests/cog.py) | **Gen 5** | Server Co-op Raid Quests with collective task boss HP, participant thresholds, EXP & badge rewards | `QuestsCog`, `service.py`, `views.py` |
| [kudos/](kudos/cog.py) | **Gen 5** | Peer Kudos & team gratitude messages, history, and period leaderboards | `KudosCog`, `service.py`, `views.py` |
| [knowledge_base/](knowledge_base/cog.py) | **Gen 5** | Multi-page Markdown Wiki docs for servers, projects, and tasks with PostgreSQL `tsvector` FTS | `KnowledgeBaseCog`, `service.py`, `views.py` |
| [custom_fields/](custom_fields/cog.py) | **Gen 5** | Dynamic JSONB EAV custom project metadata fields (dropdown/text/number/date) with GIN-indexed filtering | `CustomFieldsCog`, `service.py`, `views.py` |
| [changelog/](changelog/cog.py) | **Gen 5** | Conventional-commit (`feat:`, `fix:`, `docs:`, `perf:`) Release Notes & `CHANGELOG.md` generator + `#releases` publisher | `ChangelogCog`, `service.py`, `ChangelogPreviewView` |
| [federation/](federation/cog.py) | **Gen 5** | Cross-guild shared project federation invites, active server links, and per-guild sync channels | `FederationCog`, `service.py` |
| [assignments/](assignments/cog.py) | **Gen 5** | Multi-user & Discord Role task assignments with `first_wins` and `all_signoff` collective completion modes | `AssignmentsCog`, `service.py` |
| [privacy/](privacy/cog.py) | **Gen 5** | GDPR Right to be Forgotten impact analysis & atomic personal erasure + shared-history anonymization (`deleted_user`) | `PrivacyCog`, `service.py`, `views.py` |
| [recovery/](recovery/cog.py) | G4 + **G5** | 30-day Recycle Bin soft-delete/restore + **Self-Healing Smart Janitor** (90d archive, 30d trash purge, 180d audit rollup) | `RecoveryCog`, `service.py`, `janitor.py` |
| [organization/](organization/cog.py) | Gen 4 | Eisenhower 4D Matrix (Q1–Q4 drill-down) and guild-scoped JSONB Saved Smart Filters (`/filter`) | `OrganizationCog`, `service.py`, `EisenhowerMatrixView` |
| [history_reporting/](history_reporting/cog.py) | G4 + **G5** | Audit trail (`/history log`), **Git-style Revision Diff & Rollback** (`/history diff`), Weekly Retrospective, HTML & **`.zip` Full Backup** | `HistoryReportingCog`, `service.py`, `backup.py` |
| [routine_workflows/](routine_workflows/cog.py) | G4 + **G5** | Task templates, **dynamic template variables**, reusable **DoD checklist templates**, and `member_join`/`role_added` auto-routines | `RoutineWorkflowsCog`, `service.py`, `dynamic_variables.py` |
| [search_recommendation/](search_recommendation/cog.py) | G3 + **G5** | PostgreSQL FTS (`tsvector`), **Boolean & Attribute Search Parser** (`boolean_parser.py`), multi-factor task recommender | `SearchRecommendationCog`, `fts_engine.py`, `boolean_parser.py` |
| [storage/](storage/cog.py) | Core | Supabase Storage REST attachments (15 MB cap, extension allow-list, CDN streaming, signed URLs) | `StorageCog`, `client.py`, `service.py` |
| [calendar_feed/](calendar_feed/cog.py) | Gen 3/4 | SHA-256 tokenized private iCalendar (`.ics`) feeds served via embedded aiohttp webserver | `CalendarFeedCog`, `service.py` |
| [task_import/](task_import/cog.py) | Gen 3 | Validated UTF-8 CSV and JSON batch task importer | `TaskImportCog`, `service.py` |
| [analytics/](analytics/cog.py) | G3 + **G5** | Supabase Deno Edge Function weekly analytics bridge + Unicode sparkline trends | `AnalyticsCog`, `client.py` |
| [task_features/](task_features/service.py) | Gen 3 | Ephemeral paginated task comments and manual progress % controls integrated into `TaskActionView` | `service.py`, `views.py` |
| [recurrence/](recurrence/rules.py) | Gen 3 | Extended recurrence engine (daily, weekdays, intervals, monthly dates with month-end clamping) | `validate_rule`, `decode_rule`, `next_deadline` |
| [realtime/](realtime/service.py) | Core + G4 | Supabase Realtime Phoenix WS client, CDC router, and 1.5s debounced live project dashboard tracker | `PhoenixWSClient`, `RealtimeDispatcher`, `DashboardTracker` |
| [security_rls/](security_rls/client.py) | Gen 3/4 | Optional PostgreSQL Row Level Security adapter (`SET LOCAL app.current_user_id`) & SQL migration CLI | `RLSClient`, `scoped_user_context`, `migration_runner.py` |
| [monitoring/](monitoring/health_monitor.py) | Core | Non-blocking `QueueHandler` rotating logs, 24h error tracker, health monitor & rate-limited alert dispatcher | `HealthMonitor`, `ErrorTracker`, `AlertDispatcher` |
| [utils/](utils/webserver.py) | Core | 9-language NLP date parser, embed builders, concurrency conflict resolver, and embedded aiohttp webserver | `helpers.py`, `conflict_resolver.py`, `webserver.py` |
| [locales/](locales/i18n.py) | Core + G5 | 9-language translation catalogs stored as Python modules (`locales/*.py`) with Discord locale auto-detection | `i18n.py`, `th.py` … `de.py` |
| [supabase/](supabase/functions/weekly-analytics/index.ts) | Gen 3 | Deno TypeScript Edge Function (`weekly-analytics`) for scheduled/on-demand DM productivity snapshots | `index.ts`, `chart_builder.ts`, `discord_delivery.ts` |

---

## 🌐 9-Language Support, Smart Date Engine & Personalization

### 9-Language i18n Engine (`locales/*.py`)
The bot ships with **9 complete Python translation modules** ([locales/](locales/i18n.py)) with per-user preferences (`/lang`) and automatic Discord client locale detection:

| Code | Language | Native Name | Flag | Natural Language Date Parser Capabilities |
|:---:|---|---|:---:|---|
| `th` | Thai | ไทย | 🇹🇭 | พ.ศ. (Buddhist Era −543 offset), วันพรุ่งนี้, มกราคม–ธันวาคม, บ่าย/เย็น |
| `en` | English | English | 🇬🇧 | Relative (`+2h`, `+3d`), tomorrow at 5pm, next Friday, ISO 8601 |
| `zh` | Chinese | 中文 | 🇨🇳 | 明天, 后天, 下周五, 18点30分, 年/月/日 format |
| `ja` | Japanese | 日本語 | 🇯🇵 | 明日, 明後日, 来週金曜日, 18時30分, 年月日 format |
| `ko` | Korean | 한국어 | 🇰🇷 | 내일, 모레, 다음주 금요일, 18시 30분, 년월일 format |
| `es` | Spanish | Español | 🇪🇸 | mañana, pasado mañana, próximo viernes, a las 18:30 |
| `ru` | Russian | Русский | 🇷🇺 | завтра, послезавтра, в следующую пятницу, в 18:30 |
| `fr` | French | Français | 🇫🇷 | demain, après-demain, vendredi prochain, à 18h30 |
| `de` | German | Deutsch | 🇩🇪 | morgen, übermorgen, nächsten Freitag, um 18:30 Uhr |

### Gen 5.0 Personalization & Interactive Help
- **10 Curated Preset Themes + Custom Hex & Guild Branding** ([core/theme.py](core/theme.py)): Choose from 10 presets (`default`, `cyberpunk`, `emerald`, `sunset`, `pastel_pink`, `midnight`, `crimson`, `ocean`, `gold`, `obsidian`), create personal custom Hex palettes & progress bar styles (`/theme create`), or apply a server-wide default palette (`/theme guild`).
- **Mobile Compact Mode**: Switch between `standard` (rich fields) and `compact` (mobile-friendly density) via `/settings display`.
- **Zero-Drift Interactive `/help` Center** ([handlers/help_registry.py](handlers/help_registry.py), [handlers/help_ui.py](handlers/help_ui.py)): Organizes all **190 commands & triggers** across **12 categories** and **4 role-based workflow playbooks** (`personal`, `team`, `agile`, `admin`), verified in CI by `tests/test_help_system.py` for 100% parity with the live Discord `CommandTree`.

---

## 📖 Complete Command Directory (189 Tree Items + Reactions)

Every command below is verified against the live `CommandTree` (**33** standalone slash commands + **35** top-level groups + **5** nested level-2 subgroups = **188 leaf slash commands**, plus **1** Message Context Menu = **189 tree items**, plus **1** Reaction Trigger = **190 total items** in `/help`).

### 1. Personal Tasks, Context Menu & Reactions (16)
> 📂 Modules: [handlers/tasks_cog.py](handlers/tasks_cog.py) · [discord_native/bulk_cog.py](discord_native/bulk_cog.py) · [discord_native/reaction_cog.py](discord_native/reaction_cog.py)

<details open>
<summary><strong>View all 16 commands & triggers</strong></summary>

| Command / Trigger | Scope | Parameters | Description |
|---|:---:|---|---|
| **`Add to To-Do`** *(Context Menu)* | Personal | Right-click message | Turn any Discord message into a task with clickable jump link. |
| **`📌` / `📝` / `✅`** *(Reactions)* | Personal | React on message | React `📌`/`📝` on any message to capture as a task; react `✅` on bot embeds to complete `#id` immediately. |
| `/add` | Personal | `[task]` `[deadline]` `[priority]` | Create a personal task (modal or instant quick-add, with duplicate detection warning). |
| `/list` | Personal | — | View tasks with status filtering, pagination, and interactive quick-action dropdown. |
| `/today` | Personal | — | View tasks due today in your timezone with urgency indicators. |
| `/overdue` | Personal | — | List past-due tasks requiring immediate attention with one-click snooze/done. |
| `/digest` | Personal | — | Display your interactive daily task briefing (today + upcoming + overdue). |
| `/task` | Personal | `task_id*` | Inspect full task details (subtasks, checklist, dependencies, comments, files, action panel). |
| `/done` | Personal | `task_id*` `[force]` | Mark a task completed (awards EXP/streak; `force` bypasses incomplete DoD checklist). |
| `/delete` | Personal | `task_id*` | Soft-delete a task to Recycle Bin (recoverable via `/trash` or `/restore` for 30 days). |
| `/pin` | Personal | `task_id*` | Pin an important task to keep it anchored at the top of lists. |
| `/unpin` | Personal | `task_id*` | Remove pin from a pinned task. |
| `/recurring` | Personal | `task_id*` `interval*` `[every]` `[days_of_month]` | Configure automatic recurrence rules (daily, weekdays, weekly, monthly, custom intervals). |
| `/bulk done` | Personal | — | Multi-select open personal tasks and complete them together. |
| `/bulk snooze` | Personal | — | Multi-select open personal tasks and postpone their deadlines by 1 day. |
| `/bulk delete` | Personal | — | Multi-select personal tasks and soft-delete them with confirmation safety. |

</details>

---

### 2. Organization, Templates, Checklists & Custom Fields (25)
> 📂 Modules: [organization/cog.py](organization/cog.py) · [routine_workflows/cog.py](routine_workflows/cog.py) · [custom_fields/cog.py](custom_fields/cog.py) · [handlers/settings_cog.py](handlers/settings_cog.py)

<details>
<summary><strong>View all 25 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/category list` | Personal | — | List all default and custom categories with task counts. |
| `/category add` | Personal | — | Create a custom task category with emoji via modal. |
| `/category remove` | Personal | `category_id*` | Delete a custom category (tasks keep running with category cleared). |
| `/matrix` | Server | `[project_id]` | Plot tasks onto the 4-quadrant Eisenhower Matrix (Q1 Do First ➔ Q4 Eliminate). |
| `/filter save` | Personal | `name*` `[tags]` `[min_priority]` `[max_priority]` `[status]` `[project_id]` `[due_within_days]` `[sort_by]` | Save reusable JSONB filter criteria as a Smart List (max 25/user). |
| `/filter use` | Personal | `name*` | Execute a saved Smart List filter immediately. |
| `/filter list` | Personal | — | View all saved Smart Lists. |
| `/filter delete` | Personal | `name*` | Delete a saved Smart List by name. |
| `/checklist view` | Personal | `task_id*` | Open interactive Definition of Done (DoD) checklist toggles for a task. |
| `/checklist add` | Personal | `task_id*` `title*` | Add a DoD checklist item to a task. |
| `/checklist apply` | Personal | `task_id*` `template*` | Apply a built-in or saved DoD checklist template to a task in one command. |
| `/checklist templates` | Personal | — | Browse built-in, server-shared, and personal DoD checklist templates. |
| `/checklist save-template` | Server | `name*` `[task_id]` `[items]` `[shared]` | Save checklist items from a task or manual list as a reusable DoD template. |
| `/checklist delete-template` | Personal | `name*` | Delete one of your saved DoD checklist templates. |
| `/template list` | Personal | — | List built-in and custom task workflow templates. |
| `/template view` | Personal | `name*` | Inspect a template's subtasks, defaults, variables, and checklist. |
| `/template use` | Personal | `name*` | Instantiate parent task, subtasks, and DoD checklists with dynamic variables (`{{today}}`, `{{assignee}}`, etc.). |
| `/template create` | Personal | — | Create a reusable task + subtasks template via modal. |
| `/template from-task` | Personal | `task_id*` `name*` | Convert an existing task and its subtasks into a reusable template. |
| `/template delete` | Personal | `name*` | Delete a custom task template you created. |
| `/field create` | Project | `project_id*` `label*` `field_type*` `[options]` `[key]` `[required]` | Define a custom JSONB metadata field (`dropdown`, `text`, `number`, `date`) on a project. |
| `/field list` | Project | `project_id*` | List all custom metadata fields configured for a project. |
| `/field set` | Project | `task_id*` `[field_key]` `[value]` | Set or update custom field values on a project task (direct or interactive UI). |
| `/field filter` | Project | `project_id*` `field_key*` `value*` | Query project tasks matching a custom field value via JSONB GIN index. |
| `/field delete` | Project | `project_id*` `field_key*` | Remove a custom field definition from a project. |

</details>

---

### 3. Team Collaboration, Assignments, Workload & Federation (40)
> 📂 Modules: [collaboration/cog.py](collaboration/cog.py) (27) · [assignments/cog.py](assignments/cog.py) (5) · [time_tracking/cog.py](time_tracking/cog.py) (3) · [federation/cog.py](federation/cog.py) (5)

<details>
<summary><strong>View all 40 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/project create` | Server | `[priority]` | Create a new shared team project in this server via modal. |
| `/project list` | Server | `[status]` | Browse active/completed/archived projects with interactive selector. |
| `/project view` | Project | `project_id*` | Open a project's live dashboard (progress bar, stats, members, actions). |
| `/project board` | Project | `project_id*` `[swimlane]` | Open interactive Kanban board (`Pending`, `In Progress`, `Completed`, `Cancelled`) with swimlanes. |
| `/project add-task` | Project | `project_id*` `[priority]` `[is_private]` | Add a task directly into a shared project (supports private visibility). |
| `/project complete-task` | Project | `project_id*` `task_id*` | Mark a project task as completed (triggers Realtime CDC & broadcasts). |
| `/project my-tasks` | Server | — | Show all project tasks assigned to you in this server. |
| `/project add-member` | Project | `project_id*` `user*` `[role]` | Add a member to a project (`lead`, `member`, `viewer`) and send invite DM. |
| `/project members` | Project | `project_id*` | View and manage project members interactively. |
| `/project permissions` | Project | `project_id*` | Configure fine-grained RBAC permissions matrix per role (`member`/`viewer`). |
| `/project activity` | Project | `project_id*` | View real-time activity feed and audit trail for a project. |
| `/project set-channel` | Project | `project_id*` `channel*` | Bind a Discord text channel for real-time project task broadcasts. |
| `/project set-priority` | Project | `project_id*` `priority*` | Update the overall priority level (P0–P7) of a project. |
| `/project set-private` | Project | `project_id*` `task_id*` `is_private*` | Toggle whether a specific project task is confidential (creator & leads only). |
| `/project config-wip` | Project | `project_id*` `limit*` | Configure Kanban Work-In-Progress (WIP) limit for `In Progress` (`0` = unlimited). |
| `/project assign-role` | Project | `project_id*` `task_id*` `role*` | Assign a project task to a Discord Role and notify role members. |
| `/project dependency-add` | Project | `project_id*` `task_id*` `blocked_by_task_id*` | Add a cycle-safe blocker dependency between project tasks. |
| `/project dependency-remove` | Project | `project_id*` `task_id*` `blocked_by_task_id*` | Remove a blocker dependency between project tasks. |
| `/project workload` | Project | `project_id*` | Summarize active project tasks grouped by member, role, and unassigned queue. |
| `/project gantt` | Project | `project_id*` `[view_mode]` | Render a Gantt timeline chart (`ascii` codeblock or Pillow `image` PNG). |
| `/project critical-path` | Project | `project_id*` | Compute Critical Path Method (CPM) in pure SQL to pinpoint zero-slack bottlenecks. |
| `/project forum-mode` | Project | `project_id*` `forum_channel*` | Turn a Discord Forum Channel into a synchronized Kanban Task Board. |
| `/project sync-events` | Project | `project_id*` | Sync project milestones and critical P6/P7 deadlines to Discord Scheduled Events. |
| `/project archive` | Project | `project_id*` `[action]` | Archive or complete a project. |
| `/project budget set` | Project | `project_id*` `amount*` `[currency]` | Set total allocated budget and currency (default `THB`) for a project. |
| `/project budget rate` | Project | `project_id*` `member*` `hourly_rate*` | Set hourly billing rate for a project member. |
| `/project budget view` | Project | `project_id*` | View burn vs. budget report calculated from billable time entries. |
| `/assign users` | Server | `task_id*` `users*` `[mode]` | Assign multiple team members with `first_wins` or `all_signoff` completion mode. |
| `/assign role` | Server | `task_id*` `role*` `[mode]` | Assign an entire Discord Role to a task so everyone in that role shares it. |
| `/assign mode` | Server | `task_id*` `mode*` | Switch completion rule between `first` (First Wins) and `all` (All-Must-Sign-Off). |
| `/assign signoff` | Server | `task_id*` | Sign off your portion of a shared All-Must-Sign-Off task. |
| `/assign remove` | Server | `task_id*` `user*` | Remove a specific assignee from a shared task. |
| `/workload capacity` | Server | `[project_id]` `[member]` | Inspect team weekly capacity and **Burnout Shield** alerts. |
| `/workload assign` | Server | `task_id*` `member*` `[project_id]` | Assign a task with real-time Burnout Shield capacity warning if overloaded. |
| `/workload set-hours` | Personal | `hours*` | Configure your weekly availability hours used by Burnout Shield. |
| `/federation link` | Project | `project_id*` `target_guild_id*` `[default_role]` | Generate a cross-guild invite code to share a project with another Discord server. |
| `/federation accept` | Server | `code*` `[channel]` | Accept a cross-guild project federation invite code inside the partner server. |
| `/federation list` | Project | `project_id*` | List all Discord servers currently federated with a project. |
| `/federation set-channel` | Server | `project_id*` `channel*` | Configure this server's notification channel for federated project updates. |
| `/federation unlink` | Project | `project_id*` `[target_guild_id]` | Revoke or leave a cross-guild federation link. |

</details>

---

### 4. Agile, Scrum, Epics, Roadmaps, Poker & Standup (22)
> 📂 Modules: [agile/cog.py](agile/cog.py) (16) · [cpm_roadmap/cog.py](cpm_roadmap/cog.py) (3) · [standup/cog.py](standup/cog.py) (3)

<details>
<summary><strong>View all 22 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/sprint create` | Project | `project_id*` `name*` `[duration]` `[goal]` | Create a new Agile Sprint with name, duration, and sprint goal. |
| `/sprint start` | Project | `sprint_id*` `[project_id]` | Start a planned sprint and lock baseline scope for burndown tracking. |
| `/sprint view` | Project | `sprint_id*` | View active sprint dashboard, committed story points, and progress. |
| `/sprint backlog` | Project | `project_id*` | View project backlog tasks not yet assigned to a sprint. |
| `/sprint assign` | Project | `task_id*` `sprint_id*` `[project_id]` | Move or assign a project task into a specific sprint. |
| `/sprint set-points` | Project | `task_id*` `points*` | Assign Fibonacci Story Points (`1, 2, 3, 5, 8, 13, 21`) to a task. |
| `/sprint burndown` | Project | `sprint_id*` | Render Sprint Burndown Chart PNG comparing remaining vs. ideal points. |
| `/sprint cfd` | Project | `sprint_id*` | Generate Cumulative Flow Diagram (CFD) PNG to detect bottlenecks. |
| `/sprint velocity` | Project | `project_id*` | Analyze historical Team Velocity across sprints with PNG comparison chart. |
| `/sprint retro` | Project | `sprint_id*` `[project_id]` | Open interactive Sprint Retrospective board with Dot Voting & action-item conversion. |
| `/sprint close` | Project | `sprint_id*` `[project_id]` | Close an active sprint, record velocity, and roll incomplete tasks to backlog/next sprint. |
| `/epic create` | Project | `project_id*` `name*` `[description]` `[color]` | Create a high-level Epic grouping related tasks inside a project. |
| `/epic list` | Project | `project_id*` | List all Epics in a project with completion percentages. |
| `/epic attach` | Project | `task_id*` `epic_id*` `[project_id]` | Attach a project task to a parent Epic. |
| `/epic view` | Project | `epic_id*` | Render hierarchical Epic Tree and progress roll-up. |
| `/roadmap create` | Project | `project_id*` | Create a new Strategic Milestone on a project roadmap. |
| `/roadmap attach` | Project | `task_id*` `milestone_id*` `[project_id]` | Link a task to a Strategic Milestone for health tracking. |
| `/roadmap view` | Project | `project_id*` | View Strategic Roadmap progress and automated RAG health predictor. |
| `/poker start` | Server | `task_id*` | Launch a real-time Planning Poker card session to estimate Story Points unbiasedly. |
| `/standup config` | Server | `channel*` `[time]` | Configure team channel and daily check-in time for async standups. |
| `/standup submit` | Server | — | Open the Daily Standup modal (`Yesterday / Today / Blockers`). |
| `/standup digest` | Server | — | Compile and post today's team standup responses into the standup channel. |

</details>

---

### 5. Focus Rooms, Time Tracking, Day Planner & Calendar (17)
> 📂 Modules: [focus/cog.py](focus/cog.py) (7) · [time_tracking/cog.py](time_tracking/cog.py) (6) · [day_planner/cog.py](day_planner/cog.py) (1) · [calendar_feed/cog.py](calendar_feed/cog.py) (3)

<details>
<summary><strong>View all 17 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/focus start` | Personal | `[task_id]` | Start a durable 25/5-min Pomodoro deep-work session linked to a task. |
| `/focus status` | Personal | — | Check remaining work/break time on your active Pomodoro session. |
| `/focus stop` | Personal | — | Stop your active Pomodoro session and log elapsed hours to `actual_hours`. |
| `/focus chime toggle` | Personal | — | Toggle personal 48kHz PCM audio chimes during Voice Focus cycles. |
| `/focus voice bind` | Server | `channel*` `[work_minutes]` `[break_minutes]` | Turn a Discord Voice Channel into a synchronized Virtual Focus Room. |
| `/focus voice status` | Server | `channel*` | Check the current work/break cycle status of a Virtual Focus Room. |
| `/focus voice unbind` | Server | `channel*` | Unbind a Voice Channel from the Virtual Focus Room system. |
| `/time timer start` | Personal | `task_id*` `[note]` | Start a live stopwatch timer on a task. |
| `/time timer status` | Personal | — | Check elapsed duration of your active stopwatch timer. |
| `/time timer stop` | Personal | — | Stop the live stopwatch and save the logged time entry. |
| `/time log` | Personal | `task_id*` `hours*` `[note]` `[is_billable]` | Manually log worked hours on a task (supports billable flag for budgets). |
| `/time timesheet` | Personal | `[member]` `[period]` | View and export CSV timesheet reports (`today`, `week`, `month`, `all`). |
| `/time estimation` | Personal | `[project_id]` `[member]` | Compare estimated vs. actual hours to measure estimation accuracy. |
| `/dayplan` | Personal | `[start_time]` `[end_time]` `[focus_mins]` `[break_mins]` | Generate an ergonomic, conflict-free time-blocked daily schedule from pending tasks. |
| `/calendar link` | Personal | — | Create a private SHA-256 tokenized `.ics` calendar subscription URL. |
| `/calendar rotate` | Personal | — | Rotate and invalidate a compromised calendar subscription link. |
| `/calendar revoke` | Personal | — | Disable and delete your active calendar subscription token. |

</details>

---

### 6. Search (FTS + Boolean), Recommendations & Analytics (9)
> 📂 Modules: [search_recommendation/cog.py](search_recommendation/cog.py) (2) · [handlers/tasks_cog.py](handlers/tasks_cog.py) (3) · [analytics/cog.py](analytics/cog.py) (3) · [history_reporting/cog.py](history_reporting/cog.py) (1)

<details>
<summary><strong>View all 9 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/search` | Personal | `query*` `[status]` `[priority]` `[sort]` `[scope]` `[page_size]` | Full-Text Search (`tsvector`) + Boolean/Attribute Parser (`AND/OR/NOT`, `tag:`, `priority:`, `status:`, `due:`, `has:`, `project:`). |
| `/recommend` | Personal | `[limit]` `[scope]` `[preset]` | Multi-factor weighted task ranking (`balanced`, `urgency`, `priority`). |
| `/task-stats` | Personal | — | Interactive personal Productivity Dashboard (Score, Velocity, Timeliness, Categories). |
| `/stats overview` | Personal | — | Quick summary card of completed, pending, and overdue task counts. |
| `/stats estimation` | Personal | `[project_id]` `[member]` | Inspect time-estimation accuracy and variance across tasks or projects. |
| `/analytics snapshot` | Personal | — | Trigger an on-demand weekly productivity snapshot DM via Supabase Edge Function. |
| `/analytics weekly` | Personal | `enabled*` | Enable or disable automated weekly DM productivity digests. |
| `/analytics sparkline` | Personal | — | Plot your 7-day productivity trend using Unicode Sparklines & Braille Waves. |
| `/retrospective` | Personal | — | View your weekly personal retrospective digest (completion %, snooze bottlenecks, coaching tips). |

</details>

---

### 7. No-Code Automation, Escalation, Routines & SLA (12)
> 📂 Modules: [automation/cog.py](automation/cog.py) (9) · [routine_workflows/cog.py](routine_workflows/cog.py) (3)

<details>
<summary><strong>View all 12 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/automation create` | Server | `name*` `trigger_event*` `[condition_json]` `[action_json]` | Create a no-code Event-Condition-Action (ECA) workflow automation rule. |
| `/automation list` | Server | — | List all configured ECA automation rules in this server. |
| `/automation toggle` | Server | `rule_id*` | Enable or disable an ECA automation rule without deleting it. |
| `/automation delete` | Server | `rule_id*` | Permanently delete an ECA automation rule. |
| `/automation escalation set` | Project | `project_id*` `lead_mention*` | Configure automatic escalation lead alerts when critical tasks stall (12h L1 / 18h L2). |
| `/automation escalation status` | Server | — | Inspect currently escalated critical tasks across this server. |
| `/routine rule-add` | Server | `event*` `template*` `[role]` | Auto-assign a task template when a member joins (`member_join`) or gets a role (`role_added`). |
| `/routine rule-list` | Server | — | List active event-driven routine rules in this server. |
| `/routine rule-remove` | Server | `rule_id*` | Remove a routine rule by ID (`manage_guild` required). |
| `/sla config` | Project | `project_id*` `[p7_hours]` `[p6_hours]` `[p5_hours]` `[p4_hours]` | Configure SLA resolution hour thresholds per priority (P7–P4) on a project. |
| `/sla status` | Project | `project_id*` | View project SLA compliance rate and at-risk task countdowns. |
| `/sla breaches` | Server | `[project_id]` | List active or recent SLA-breached tasks needing attention. |

</details>

---

### 8. Gamification 2.0: RPG, Quests, Kudos, Streaks & Vacation (15)
> 📂 Modules: [gamification/cog.py](gamification/cog.py) (9) · [quests/cog.py](quests/cog.py) (3) · [kudos/cog.py](kudos/cog.py) (3)

<details>
<summary><strong>View all 15 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/level` | Personal | `[member]` | View your or a teammate's Productivity RPG Level, Title, and EXP progress bar. |
| `/rpg status` | Personal | `[member]` | Inspect detailed RPG stats, EXP multipliers, class tier, and rank. |
| `/rpg leaderboard` | Server | — | Rank server members by Productivity RPG Level and total EXP. |
| `/quest view` | Server | — | View active Server Co-op Raid Quest boss HP and collective progress. |
| `/quest list` | Server | — | Browse current and completed Guild Co-op Quests in this server. |
| `/quest create` | Server | `title*` `target_tasks*` `[days]` `[min_tasks]` `[exp_reward]` `[badge_reward]` `[description]` | Launch a new Server Co-op Quest with target tasks, EXP, and badge rewards. |
| `/kudos send` | Server | `to*` `reason*` `[task_id]` | Send appreciation Kudos points and a thank-you note to a teammate. |
| `/kudos history` | Server | `[member]` | View recent Kudos messages received by you or a member. |
| `/kudos leaderboard` | Server | `[period]` | View top teammates by Kudos gratitude score. |
| `/streak` | Personal | `[heatmap]` | View your completion streak and optional **365-Day Contribution Heatmap PNG** (`heatmap:True`). |
| `/habits` | Personal | — | Inspect unlocked productivity badges, milestones, and recurring consistency. |
| `/leaderboard` | Server | `[period]` | View server shared-task completion leaderboard (`week` / `month`). |
| `/vacation start` | Personal | `days*` `[reason]` | Activate Vacation Mode (1–90 days) to shield your streak while taking time off. |
| `/vacation status` | Personal | — | Check remaining Vacation Mode days and Streak Freeze tokens. |
| `/vacation stop` | Personal | — | End Vacation Mode early and resume normal streak tracking. |

</details>

---

### 9. Wiki Docs, Changelogs, Attachments, Diff, Backup & Recovery (15)
> 📂 Modules: [knowledge_base/cog.py](knowledge_base/cog.py) (5) · [changelog/cog.py](changelog/cog.py) (2) · [storage/cog.py](storage/cog.py) (2) · [history_reporting/cog.py](history_reporting/cog.py) (2) · [handlers/tasks_cog.py](handlers/tasks_cog.py) (1) · [task_import/cog.py](task_import/cog.py) (1) · [recovery/cog.py](recovery/cog.py) (2)

<details>
<summary><strong>View all 15 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/doc create` | Server | `doc_type*` `[project_id]` `[task_id]` `[title]` `[file]` | Create a Markdown Wiki Doc attached to a server, project, or task (modal or `.md` upload). |
| `/doc view` | Server | `document*` | Read a Markdown Wiki document by ID or slug with paginated preview. |
| `/doc edit` | Server | `document*` `[file]` | Update an existing Markdown Wiki document via modal or `.md` upload. |
| `/doc list` | Server | `[project_id]` `[task_id]` `[doc_type]` `[query]` | Browse or Full-Text Search (`tsvector`) across Markdown Wiki docs. |
| `/doc delete` | Server | `document*` | Delete a Markdown Wiki document. |
| `/changelog generate` | Project | `project_id*` `[sprint_id]` `[start_date]` `[end_date]` `[version]` `[export_file]` | Auto-group completed tasks (`feat:`, `fix:`, `docs:`, `perf:`) into Release Notes or `CHANGELOG.md`. |
| `/changelog set-channel` | Project | `project_id*` `channel*` | Set the `#releases` announcement channel for project changelog publishing. |
| `/attach` | Personal | `task_id*` `file*` | Upload a file attachment (max 15 MB) to Supabase Storage for a task. |
| `/attachments` | Personal | `task_id*` | Browse, download (signed URLs), or delete file attachments on a task. |
| `/history log` | Personal | `task_id*` | Inspect chronological audit trail of edits, priority changes, and snoozes. |
| `/history diff` | Personal | `task_id*` `[revision_id]` | Compare task description revisions as a Git-style unified diff (`+`/`-`) with 1-click Rollback. |
| `/export` | Personal | `[format]` `[scope]` | Export tasks as Offline Interactive **HTML**, **CSV**, or **Complete `.zip` Backup Bundle**. |
| `/import` | Personal | `file*` `[missing_deadline]` | Bulk import tasks safely from UTF-8 CSV or JSON with validation preview. |
| `/trash` | Personal | — | Open the 30-day Recycle Bin browser with Restore & Permanent Purge controls. |
| `/restore` | Personal | `task_id*` | Restore a soft-deleted task and its subtasks from the Recycle Bin by ID. |

</details>

---

### 10. Settings, Themes, Help, GDPR Privacy & Monitoring (19)
> 📂 Modules: [handlers/settings_cog.py](handlers/settings_cog.py) (13) · [privacy/cog.py](privacy/cog.py) (1) · [handlers/monitoring_cog.py](handlers/monitoring_cog.py) (5)

<details>
<summary><strong>View all 19 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/setup` | Personal | `[timezone]` | Configure your timezone (e.g., `Asia/Bangkok`, `UTC`) and alert channel. |
| `/lang` | Personal | — | Switch bot UI language across 9 supported languages. |
| `/help` | Personal | `[query]` `[category]` `[ephemeral]` | Open the interactive Help Center (12 categories, 4 playbooks, live search). |
| `/settings display` | Personal | `[mode]` | Toggle display density between `standard` and `compact` (mobile-friendly). |
| `/settings theme` | Personal | `[theme]` | Quick-apply a preset or saved custom embed theme palette. |
| `/theme list` | Personal | — | View active palette, 10 built-in themes, and your saved custom Hex palettes. |
| `/theme select` | Personal | `[theme]` | Select a preset theme or saved custom palette with live preview. |
| `/theme create` | Personal | — | Design a custom Hex color palette and progress-bar style via modal. |
| `/theme delete` | Personal | `[name]` | Delete one of your saved custom color palettes. |
| `/privacy delete-my-data` | Personal | — | Permanently erase personal data & anonymize shared project history to `[Deleted User]` (GDPR). |
| `/theme guild` | Admin | — | Configure server-wide default Hex theme palette for shared embeds. |
| `/monitoring setup` | Admin | — | Configure real-time error alerts & admin log channel via modal. |
| `/monitoring status` | Admin | — | View current monitoring & alert configuration for this server. |
| `/health` | Admin | — | Inspect live DB ping latency, memory usage, uptime, and system health. |
| `/errors` | Admin | — | View top aggregated bot errors recorded during the last 24 hours. |
| `/cmdstats` | Admin | — | Inspect command invocation counts since bot startup. |
| `/admin stats` | Owner | — | Bot-wide global metrics across all guilds, users, tasks, caches, and rate limiter. |
| `/admin cache_purge` | Owner | — | Purge expired in-memory user & query cache entries immediately. |
| `/admin janitor` | Owner | `[action]` `[archive_days]` `[trash_days]` `[audit_days]` | Run Smart Janitor manually: archive done tasks >90d, purge trash >30d, compact audits >180d. |

</details>

---

## 🎛️ Interactive UI, Visual Charts & Defensive Design

### 5-Row Personal Task Action Panel (`TaskActionView`)

Every personal task embed includes a persistent, defensive interactive control panel ([handlers/task_views.py](handlers/task_views.py)):

```text
┌────────────────────────────────────────────────────────────────────────┐
│  🔴 #108 Deploy Production Microservices                               │
│  📅 Tomorrow at 18:30 (Asia/Bangkok) · ⏱️ in 22 hours                  │
│  📁 Category: DevOps · ⚡ Priority: P6 Critical · 📈 Progress: [████░░] 60%│
├────────────────────────────────────────────────────────────────────────┤
│  Row 0:  [ ✅ Mark Done ]   [ ✏️ Edit ]      [ 📍 Pin/Unpin ]  [ ➕ Subtask ] │
│  Row 1:  [ 🗑️ Delete ]      [ ⏰ Snooze ]    [ 📎 Files ]                    │
│  Row 2:  [ 🏷️ Select Category Dropdown (Work, Study, Health...)      ▼ ]│
│  Row 3:  [ ⚡ Select Priority Dropdown (P0 Normal ➔ P7 Emergency)    ▼ ]│
│  Row 4:  [ 📈 Progress ]   [ 💬 Comments ]  [ ☑️ Checklist ] [ 📜 History ] │
└────────────────────────────────────────────────────────────────────────┘
```

### Pure-Python Visualization & Audio Engines
- **Charts & Heatmaps ([visualization/](visualization/service.py))**: Renders crisp high-DPI PNG images entirely in-process using `Pillow` (offloaded via `asyncio.to_thread`):
  - **365-Day Contribution Heatmap** (`heatmap_renderer.py`) for `/streak heatmap:True`
  - **Sprint Burndown**, **Cumulative Flow Diagram (CFD)**, and **Velocity Comparison Charts** (`sprint_charts.py`)
  - **Gantt Chart PNG & ASCII Renderer** ([cpm_roadmap/gantt_renderer.py](cpm_roadmap/gantt_renderer.py))
  - **Unicode Block & Braille Sparklines** (`sparklines.py`) for `/analytics sparkline`
- **Zero-FFmpeg Voice Chimes ([focus/audio_synth.py](focus/audio_synth.py))**: Synthesizes 48kHz stereo PCM harmonic chimes directly in memory for Virtual Voice Focus Room work/break transitions.

### Defensive Architecture Principles
1. **User Identity & Guild Isolation**: Every button, modal, and select verifies caller identity and project/guild boundaries.
2. **Persistent View Hydration**: `register_all_persistent_views()` binds recent active task views at startup (configurable via `PERSISTENT_VIEWS_LIMIT` / `PERSISTENT_VIEWS_MAX_DAYS`) so buttons continue working across restarts.
3. **Optimistic Locking & Atomic Transitions**: Task completions, sprint starts, standup claims, and checklist EXP awards use atomic SQL `RETURNING` / `FOR UPDATE` guards to prevent duplicate writes under concurrent clicks.
4. **DoD Checklist, Duplicate & Burnout Guards**: `/done` warns when Definition of Done items remain unchecked; `/add` warns on `>= 80%` similar tasks via `heuristics/dedup.py`; `/workload assign` warns when assigning over weekly capacity; `all_signoff` tasks require every assigned member to sign off before completion.

---

## ⚡ Performance, Caching & Scalability

### 1. True LRU Caching Engine ([core/database.py](core/database.py))
All in-memory caches use thread-safe `collections.OrderedDict.move_to_end()` O(1) **True LRU** eviction:
- **`UserCache`**: `max_size=5,000`, TTL `300s` (caches `lang`, `timezone`, `channel_id`, `role`, `theme`, `weekly_retrospective`, `display_mode`).
- **`StatsCache`**: `max_size=5,000`, TTL `60s` (caches combined single-CTE productivity analytics).
- **`QueryCache` (L1 Read Cache)**: `max_size=2,048`, TTL `DB_QUERY_CACHE_TTL` (default `30.0s`).
  - **Table-Scoped Invalidation across all 60 `_KNOWN_TABLES`**: Word-boundary regex tags queries with their exact table dependencies so mutations only evict affected entries (zero drift: 60/60 match against all schema tables).
  - **Heartbeat-Write Bypass**: Background updates touching only `last_reminder`, `last_active`, `last_digest_date`, or `dm_reminded` skip cache invalidation to preserve high hit rates.
  - **Write-SQL Safety**: `INSERT/UPDATE/DELETE ... RETURNING` and mutating CTEs (`WITH ... INSERT/UPDATE/DELETE`) automatically bypass read caching and invalidate impacted tables.

### 2. Connection Pool, Bounded `BulkWriter` & Non-Blocking Logs
- **`asyncpg` Pool**: `min_size=1`, `max_size=2..20` (`DB_POOL_SIZE=5`), `statement_cache_size=0` (Supabase/PgBouncer safe), `ssl="require"`, UTC session timezone, exponential backoff with jitter retries on transient errors.
- **Bounded `BulkWriter`**: Decouples `audit_log` writes (`interval_ms=500`, `max_queue_size=10,000`, `chunk_size=50`, `_MAX_ITEM_RETRIES=5`) with transactional batch commit and per-item fallback.
- **Non-Blocking Logging ([monitoring/logger_setup.py](monitoring/logger_setup.py))**: Uses `QueueHandler(maxsize=10,000)` + `QueueListener` writing to rotating `logs/bot.log` (5MB×5), `logs/errors.log` (2MB×10), and `logs/commands.log` (10MB×7).

### 3. Targeted Partial, GIN & Trigram Indexes (v27–v28 & v45–v48)
- Partial B-tree indexes eliminate full-table scans on recurring tasks, DM reminders, daily digests, weekly retrospectives, streak reminders, active focus sessions, active dashboards, Recycle Bin trash, and Janitor archive eligibility.
- Unique partial indexes enforce invariants atomically at the DB layer (one active sprint per project, one active theme per user, guild-scoped `saved_filters` uniqueness).
- GIN indexes power `tasks.search_vector`, `project_documents` FTS, `tasks.custom_fields` JSONB, and `pg_trgm` trigram similarity on `tasks.task`.
- **Index Deduplication (v45 & v48)**: Removed 13 redundant/prefix-duplicate indexes to reduce PostgreSQL write amplification.

---

## 🔄 Background Automation, Schedulers (12 Loops) & Listeners

### 12 Active `@tasks.loop` Schedulers

| Loop | Cog Module | Default Cadence | Primary Responsibility & Guards |
|---|---|:---:|---|
| `reminder_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `30 min` (`REMINDER_INTERVAL_MIN`) | Channel/DM warnings for approaching & overdue tasks (`last_reminder` debounce + private task DM routing) |
| `recurring_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `60 min` (`RECURRING_INTERVAL_MIN`) | Renews due recurring tasks under `FOR UPDATE SKIP LOCKED` with O(1) fast-forward |
| `deadline_dm_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `15 min` (`DM_REMINDER_INTERVAL_MIN`) | Sends private DM alerts at 24h, 3h, and 1h thresholds (`dm_reminded` bitmask) |
| `daily_digest_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `1 min` | Dispatches user-configured Daily Digest in local timezone (`last_digest_date` guard) |
| `weekly_retrospective_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `1 min` | Dispatches Sunday 20:00 local Weekly Retrospective DM (weekend UTC guard + atomic claim) |
| `cleanup_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `10 min` | Prunes expired in-memory cache entries and stale transient state |
| `janitor_loop` *(Gen 5)* | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `24 hours` | Runs Smart Janitor: archives done tasks >90d, purges trash >30d, rolls up audit logs >180d |
| `session_loop` | [focus/cog.py](focus/cog.py) | `15 sec` | Advances durable Pomodoro work/break cycles; auto-stops if task completed or deleted |
| `voice_room_loop` *(Gen 5)* | [focus/cog.py](focus/cog.py) | `20 sec` | Advances Virtual Voice Focus Room cycles, updates voice status & plays PCM chime |
| `streak_reminder_loop` | [gamification/cog.py](gamification/cog.py) | `1 min` | Evening 20:00 local streak-preservation reminders (respects Vacation Mode) |
| `escalation_and_sla_loop` *(Gen 5)* | [automation/cog.py](automation/cog.py) | `5 min` | Fires L1 (12h) / L2 (18h) critical task escalations and 75% warning / 100% SLA breach alerts |
| `standup_schedule_loop` *(Gen 5)* | [standup/cog.py](standup/cog.py) | `1 min` | Dispatches scheduled Daily Standup prompt embeds (`last_sent_date` atomic claim) |

### Continuous Workers & Event Listeners
- **Background Workers (2)**: `BulkWriter` (`500ms` / 50-item chunks) and `DashboardTracker` (`1.5s` debounce on Supabase Realtime CDC updates).
- **Cog Event Listeners (4)**: `on_voice_state_update` (`focus/cog.py`), `on_member_update` & `on_member_join` (`routine_workflows/cog.py`), `on_raw_reaction_add` (`discord_native/reaction_cog.py`).

---

## 🛡️ Security, RBAC, GDPR & Row Level Security (RLS)

1. **Input Validation & Sliding-Window Rate Limiter ([core/security.py](core/security.py))**:
   - Strips NUL/control chars, enforces field length caps, and blocks SQLi/XSS payloads without false positives on normal English task verbs.
   - Thread-safe LRU-bounded (`10,000` buckets) rate limits: `command` (30/min), `task` (100/hr), `search` (10/min), `export` (5/day), block duration `300s`.
2. **Granular RBAC & Federation Boundaries ([collaboration/service.py](collaboration/service.py))**:
   - 3 roles (`lead`, `member`, `viewer`) + 6 configurable permissions (`can_create_tasks`, `can_edit_tasks`, `can_change_deadline`, `can_assign_tasks`, `can_delete_tasks`, `can_manage_dependencies`).
   - Cross-guild federation enforces **home-guild admin boundaries** so partner-guild admins cannot escalate privileges on another server's project.
3. **SSRF, CSV, HTML & iCal Hardening**:
   - **SSRF Guard** ([history_reporting/backup.py](history_reporting/backup.py)): HTTPS-only, blocks private/loopback/link-local/metadata IPs, pins to `SUPABASE_URL` host, `allow_redirects=False`.
   - **CSV Formula Sanitization**: Escapes leading `=`, `+`, `-`, `@`, `\t`, `\r` in CSV exports.
   - **HTML & iCal Escaping**: `html.escape()` on all dynamic HTML export fields; RFC 5545 escaping & 75-octet folding on `.ics` feeds.
4. **GDPR Right to be Forgotten ([privacy/](privacy/service.py))**:
   - `/privacy delete-my-data` computes impact preview, then atomically erases personal records & storage attachments while anonymizing shared project history to the `deleted_user` (`[Deleted User]`) sentinel.
5. **Optional PostgreSQL Row Level Security ([security_rls/](security_rls/migration_runner.py))**:
   - **4 versioned SQL files** (`01_rls_functions.sql` … `04_rls_categories_attachments.sql`): **8 `SECURITY DEFINER` helpers** (with `REVOKE EXECUTE` from `PUBLIC`/`anon`), **8 RLS-enabled tables** (`tasks`, `task_assignments`, `projects`, `project_members`, `categories`, `task_attachments`, `project_activity_log`, `calendar_feed_tokens`), and **28 policies**.
   - Note: Default bot DB calls do not automatically set per-user RLS context; validate database roles in staging before enabling:
     ```bash
     python -m security_rls.migration_runner --dry-run
     python -m security_rls.migration_runner --apply
     python -m security_rls.migration_runner --export
     python -m security_rls.migration_runner --rollback
     ```

---

## 🐘 Database Schema History (Auto-Migrations v1 ➔ v48)

`core/database.py` automatically runs all **48 sequential migrations** on startup, serialized across instances via `pg_advisory_lock(74219047)` with per-statement savepoints inside each version transaction, managing **60 unique PostgreSQL tables**.

<details>
<summary><strong>View full migration history (v1 ➔ v48)</strong></summary>

| Version | Scope & Added Tables / Columns | Purpose |
|:---:|---|---|
| **v1–v7** | `users`, `categories`, `tasks`, `audit_log`, `schema_version`, `task_comments`, `user_achievements`, subtasks, pins, recurring, tags, `dm_reminded` | Core task management, comments, badges & DM reminder bitmask |
| **v8–v12** | 9-language constraint, `guild_settings`, `last_digest_date`, `digest_hour`, `tasks.completed_at` | Internationalization, per-guild settings & digest tracking |
| **v13–v17** | `projects`, `project_members`, `project_activity_log`, `task_attachments`, `tasks.search_vector` (GIN), `supabase_realtime` pub, project priority & manual progress | Shared projects, attachments, Full-Text Search & Realtime CDC |
| **v18–v22** | `focus_sessions`, `recurrence_rule` JSONB, `task_completion_events`, `project_task_threads`, `project_task_dependencies`, `project_task_role_assignments`, `calendar_feed_tokens` (RLS) | Durable Pomodoro, streaks, threads, dependencies, role routing & iCal feeds |
| **v23–v26** | `task_templates`, `task_checklists`, `routine_event_rules`, `is_deleted`/`deleted_at`/`is_private`, `project_role_permissions`, `saved_filters`, weekly retrospective fields | Templates, DoD checklists, Recycle Bin, private tasks, RBAC, Smart Filters & Retrospectives |
| **v27–v28** | Partial B-tree indexes for recurring, DM reminders, channel reminders, active focus sessions, daily digest, weekly retro, streak reminder & active root tasks | **Performance & Stability Phases 1–2**: Zero-lag background loops |
| **v29–v32** | `sprints`, `epics`, `tasks.sprint_id`/`epic_id`/`story_points`, `task_time_logs`, `estimated_hours`, `automation_rules`, `user_rpg_profiles`, `coop_quests` | **Gen 5.0 Core**: Agile Sprints/Epics, Time Tracking, ECA Automation & Gamification 2.0 |
| **v33–v36** | `project_documents`, `task_revisions`, `checklist_templates`, `tasks.custom_fields` (JSONB+GIN), `project_federation_guilds`, `task_assignees`, `project_milestones`, `sprint_retros`, `tasks_archive` | **Gen 5.0 Core**: Wiki Docs, Diff Rollback, Custom Fields, Federation, Roadmaps & Archival |
| **v37–v41** | `voice_focus_rooms`, `user_chime_settings`, `project_scheduled_events`, `project_forum_configs`, `task_forum_posts`, `standup_configs`, `daily_standups`, `active_time_timers`, `user_workload_capacities`, budgets/rates, `task_escalations`, `project_sla_policies`, `task_sla_tracking`, `pg_trgm` trigram index, `projects.lead_id` | **Gen 5.0 Ecosystem**: Voice Focus, Forum Kanban, Events Sync, Standups, Burnout Shield, Budgets, Escalations, SLA & Trigram Dedup |
| **v42–v44** | `guild_quests`, `guild_quest_participants`, `peer_kudos`, `project_custom_fields`, enriched wiki/revisions, `release_channel_id`, `'deleted_user'` sentinel, `federation_invites`, `task_role_assignments`, `task_assignment_signoffs`, `assignment_mode`, `audit_log_summary`, `user_themes`, `guild_themes`, `display_mode` | **Gen 5.0 Pillars 8–10**: Quests, Kudos, Custom Fields, Changelogs, Federation Invites, Multi-Signoff, GDPR Sentinel, Custom Themes & Compact Mode |
| **v45** | 13 hot-path indexes (`task_assignments`, dependencies, custom fields, active dashboards, unique active sprint, standups, ECA rules, critical pending tasks, SLA, kudos, audit) + drop `idx_tasks_owner` | **Performance & Stability Phase 3**: Eliminate hot-path sequential scans |
| **v46** | `uq_project_scheduled_events_entity`, `task_checklists.exp_awarded`, `standup_configs.last_sent_date`, `uq_user_themes_one_active` | **Performance & Stability Phase 4**: Atomic idempotency & single-active-theme guard |
| **v47** | `idx_tasks_deleted_at`, `idx_tasks_archive_eligible`, `idx_task_attachments_task_id`, `sprint_retros.converted_at` | **Performance & Stability Phase 5**: Janitor partial indexes & idempotent retro conversion |
| **v48** | `users.vacation_start`, `idx_users_streak_reminder`, guild-scoped `uq_saved_filters_owner_guild_name`, drop 12 duplicate/prefix-redundant indexes | **Performance & Stability Phase 6**: Anti-retroactive vacation guard, filter scoping & lower write amplification |

</details>

---

## 🌩️ Supabase Realtime, Storage & Edge Functions

- **Supabase Realtime CDC ([realtime/](realtime/service.py))**: Phoenix WebSocket client subscribing to `realtime:public:tasks` WAL changes, coalescing rapid updates within `1.5s` (`DashboardTracker`) into a single embed edit, with jittered exponential backoff reconnect.
- **Supabase Storage ([storage/](storage/client.py))**: Async REST client for task attachments (15 MB cap, extension allow-list, direct Discord CDN streaming with bounded `Semaphore(4)`, signed URLs for private buckets).
- **Supabase Deno Edge Function ([supabase/functions/weekly-analytics/](supabase/functions/weekly-analytics/index.ts))**: TypeScript Edge Function invoked via `/analytics snapshot` or weekly cron to compute metrics, build QuickChart visuals, and deliver DM reports.

---

## 📅 Private Calendar Feeds & Async Webserver

The embedded `aiohttp` web server ([utils/webserver.py](utils/webserver.py)) runs non-blocking on the bot's main event loop:

```text
GET /                       -> 200 JSON {"status": "online", "uptime_s": ...}
GET /health                 -> 200 JSON {"status": "ok"}
GET /ready                  -> 200/503 Readiness probe (live PostgreSQL SELECT 1, 3s timeout)
GET /metrics                -> 200 JSON Internal telemetry (DB pool, caches, BulkWriter)
                               • Fail-closed: requires Bearer METRICS_AUTH_TOKEN, or direct loopback without proxy headers (401/403)
GET /calendar/{token}.ics   -> 200 text/calendar; charset=utf-8 (Cache-Control: private, no-store)
                               • Protected by Semaphore(4), per-IP 30 req/60s rate limit (429), and optional TRUST_PROXY
```

### Calendar Sync Setup
1. Run `/calendar link` in Discord to generate your SHA-256 tokenized HTTPS `.ics` URL (requires `CALENDAR_PUBLIC_URL`).
2. Subscribe from **Google Calendar** (*Other calendars ➔ From URL*), **Apple Calendar**, or **Outlook**.
3. Use `/calendar rotate` or `/calendar revoke` at any time if a URL is exposed.

---

## 🚀 Installation & Deployment Guide

### Prerequisites
- **Python 3.11 – 3.14** (CI tests on 3.11 and 3.14)
- **Supabase PostgreSQL** project (Free or Pro tier)
- **Discord Bot Application** with `applications.commands` & `bot` scopes and **Server Members** + **Message Content** privileged intents enabled

### 1. Clone & Install Dependencies
```bash
git clone https://github.com/Punk1107/todo-list-bot-gen2.git
cd todo-list-bot-gen2

python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
```
> Key runtime packages ([requirements.txt](requirements.txt)): `discord.py>=2.4.0`, `asyncpg>=0.29.0`, `aiohttp>=3.9.0`, `aiofiles>=23.2.1`, `Pillow>=10.0.0`, `pytz>=2024.1`, `psutil>=5.9.0`, `python-dotenv>=1.0.0`, and `uvloop>=0.19.0` (non-Windows).

### 2. Configure Environment
```bash
cp .env.example .env
# Edit .env with your Discord token and Supabase PostgreSQL credentials
```

### 3. Initialize Database & Optional RLS
Startup automatically applies all **48 sequential migrations** (`v1`–`v48`). Optional PostgreSQL RLS policies can be validated and applied separately:
```bash
python -m security_rls.migration_runner --dry-run
python -m security_rls.migration_runner --apply
```

### 4. Deploy Deno Edge Function (Optional)
```bash
cd supabase
supabase secrets set DISCORD_BOT_TOKEN="your_discord_bot_token"
supabase functions deploy weekly-analytics
```

### 5. Launch the Bot
```bash
python main.py
```

---

## ⚙️ Environment Variables Reference

All configuration fields defined in [core/config.py](core/config.py), [.env.example](.env.example), [main.py](main.py), and [utils/webserver.py](utils/webserver.py):

<details open>
<summary><strong>Core Bot, Database & Rate Limits</strong></summary>

| Variable | Required | Default | Description |
|---|:---:|:---:|---|
| `DISCORD_TOKEN` | **Yes** | — | Discord Bot Token from Developer Portal |
| `SUPABASE_HOST` | **Yes** | — | PostgreSQL / Supabase pooler host |
| `SUPABASE_PORT` | No | `5432` | PostgreSQL port |
| `SUPABASE_DB` | No | `postgres` | PostgreSQL database name |
| `SUPABASE_USER` | **Yes** | — | PostgreSQL database user |
| `SUPABASE_PASSWORD` | **Yes** | — | PostgreSQL database password |
| `DB_POOL_SIZE` | No | `5` | `asyncpg` pool size (clamped `2..20`) |
| `DB_TIMEOUT` | No | `30` | Query `command_timeout` in seconds |
| `DB_QUERY_CACHE_TTL` | No | `30.0` | L1 `QueryCache` TTL in seconds (`0` = disabled) |
| `DB_BULK_WRITE_INTERVAL_MS` | No | `500` | `BulkWriter` flush interval in milliseconds |
| `BOT_OWNER_IDS` | No | `""` | Comma-separated Discord user IDs for `/admin` commands |
| `DEFAULT_TIMEZONE` | No | `Asia/Bangkok` | Default timezone for new users |
| `DEFAULT_LANG` | No | `th` | Default UI language (`th`, `en`, `zh`, `ja`, `ko`, `es`, `ru`, `fr`, `de`) |
| `COMMAND_PREFIX` | No | `!` | Legacy prefix (`/` in `.env.example`; bot uses slash commands) |
| `DEBUG_GUILD_ID` | No | — | Optional guild ID for instant slash-command sync during development |
| `PERSISTENT_VIEWS_LIMIT` | No | `500` | Max historical task views re-registered on startup |
| `PERSISTENT_VIEWS_MAX_DAYS` | No | `30` | Max age (days) of tasks hydrated into persistent views on startup |
| `RATE_COMMANDS_PER_MIN` | No | `30` | Max commands/minute per user |
| `RATE_TASKS_PER_HOUR` | No | `100` | Max task creations/hour per user |
| `RATE_SEARCHES_PER_MIN` | No | `10` | Max searches/minute per user |
| `RATE_EXPORTS_PER_DAY` | No | `5` | Max exports/day per user |
| `RATE_BLOCK_SECONDS` | No | `300` | Cooldown block duration (seconds) after exceeding rate limits |
| `MAX_INPUT_LENGTH` | No | `2000` | Generic input length ceiling |
| `MAX_TASK_NAME_LENGTH` | No | `200` | Maximum task title length |
| `MAX_DESCRIPTION_LENGTH` | No | `1000` | Maximum task description length |

</details>

<details>
<summary><strong>Notifications, Webserver, Monitoring & Supabase Realtime / Storage</strong></summary>

| Variable | Required | Default | Description |
|---|:---:|:---:|---|
| `REMINDER_INTERVAL_MIN` | No | `30` | Interval (min) for deadline channel reminders |
| `RECURRING_INTERVAL_MIN` | No | `60` | Interval (min) for recurring task renewal |
| `OVERDUE_REMIND_HOURS` | No | `6` | Cooldown (hours) between repeat overdue alerts |
| `DM_REMINDER_INTERVAL_MIN` | No | `15` | Interval (min) for 24h / 3h / 1h deadline DM checks |
| `DAILY_SUMMARY_ENABLED` | No | `true` | Master toggle for daily summary digest |
| `DAILY_SUMMARY_HOUR` | No | `8` | Default local hour (`0–23`) for daily digest |
| `WEBSERVER_ENABLED` | No | `true` | Enable embedded `aiohttp` web server |
| `WEBSERVER_HOST` | No | `0.0.0.0` | Web server bind address |
| `PORT` / `WEBSERVER_PORT` | No | `8080` | Listening port (`PORT` takes precedence on PaaS hosts) |
| `CALENDAR_PUBLIC_URL` | No | — | Public HTTPS base URL for `/calendar/{token}.ics` feeds |
| `METRICS_AUTH_TOKEN` | No | `""` | Bearer token required for remote `/metrics` access |
| `TRUST_PROXY` | No | `false` | Trust rightmost `X-Forwarded-For` IP for `/calendar` rate limiting |
| `MONITORING_ENABLED` | No | `true` | Master toggle for health monitor, error tracker & alerts |
| `ADMIN_LOG_CHANNEL_ID` | No | — | Fallback Discord channel ID for operator alerts |
| `HEALTH_CHECK_INTERVAL_MIN` | No | `5` | Periodic health check interval (minutes) |
| `ALERT_RATE_LIMIT_SEC` | No | `300` | Cooldown (seconds) between duplicate error alerts per guild |
| `SUPABASE_URL` | No | — | Supabase REST URL (`https://<ref>.supabase.co`) |
| `SUPABASE_KEY` | No | — | Supabase API key (fallback: `SUPABASE_SECRET_KEY` → `SUPABASE_SERVICE_ROLE_KEY`) |
| `SUPABASE_REALTIME_ENABLED` | No | `true` | Enable Supabase Realtime Phoenix WS listener |
| `SUPABASE_REALTIME_HEARTBEAT_SEC` | No | `30` | Phoenix WS heartbeat interval (seconds) |
| `SUPABASE_REALTIME_DEBOUNCE_SEC` | No | `1.5` | Live dashboard update debounce window (seconds) |
| `SUPABASE_REALTIME_RECONNECT_BASE_SEC` | No | `1.0` | Exponential backoff base delay for WS reconnect |
| `SUPABASE_REALTIME_MAX_RECONNECT` | No | `0` | Max reconnect attempts (`0` = unlimited) |
| `SUPABASE_STORAGE_ENABLED` | No | `true` | Enable Supabase Storage file attachments |
| `SUPABASE_STORAGE_BUCKET` | No | `task-attachments` | Supabase Storage bucket name |
| `MAX_ATTACHMENT_SIZE_MB` | No | `15` | Per-file upload cap in MB |
| `SUPABASE_STORAGE_ALLOWED_EXT` | No | `png,jpg,jpeg,gif,webp,pdf,docx,xlsx,pptx,txt,csv,md,zip` | Allowed attachment file extensions |

</details>

---

## 🧪 Test Suite & Quality Assurance (59 Test Modules)

The repository maintains **59 `tests/test_*.py` modules** (**781 test cases, 126 subtests passed**), executed automatically on every push & PR via [.github/workflows/tests.yml](.github/workflows/tests.yml) across **Python 3.11 and 3.14**:

```bash
python -m compileall -q .
python -m pytest -q
```

| Coverage Domain | Modules | Key Test Files |
|---|:---:|---|
| **Database, Migrations & Performance/Stability** | 13 | [test_perf_stability_1.py](tests/test_perf_stability_1.py), [test_perf_stability_2.py](tests/test_perf_stability_2.py), [test_sql_split.py](tests/test_sql_split.py), [test_conflict_resolution.py](tests/test_conflict_resolution.py), `test_migration_v36.py` … `test_migration_v44.py` |
| **Security, RLS, Privacy, RBAC & Recovery** | 5 | [test_rls_policies.py](tests/test_rls_policies.py), [test_project_permissions.py](tests/test_project_permissions.py), [test_private_tasks.py](tests/test_private_tasks.py), [test_trash_recovery.py](tests/test_trash_recovery.py), [test_pillar10.py](tests/test_pillar10.py) |
| **Core Tasks, Organization, Search, UX & Help Parity** | 14 | [test_collaboration_scope.py](tests/test_collaboration_scope.py), [test_search_recommendation.py](tests/test_search_recommendation.py), [test_help_system.py](tests/test_help_system.py), [test_eisenhower_matrix.py](tests/test_eisenhower_matrix.py), [test_saved_filters.py](tests/test_saved_filters.py), [test_routine_workflows.py](tests/test_routine_workflows.py), [test_recurrence_rules.py](tests/test_recurrence_rules.py), [test_date_parser_i18n.py](tests/test_date_parser_i18n.py), [test_locales.py](tests/test_locales.py), [test_theme_personalization.py](tests/test_theme_personalization.py), [test_ux_improvements.py](tests/test_ux_improvements.py), [test_focus_mode.py](tests/test_focus_mode.py), [test_reminders.py](tests/test_reminders.py), [test_task_features.py](tests/test_task_features.py) |
| **Gen 5.0 Feature Suites** | 16 | [test_agile_scrum.py](tests/test_agile_scrum.py), [test_cpm_roadmap.py](tests/test_cpm_roadmap.py), [test_time_tracking.py](tests/test_time_tracking.py), [test_automation_engine.py](tests/test_automation_engine.py), [test_heuristics_dayplan.py](tests/test_heuristics_dayplan.py), [test_visualization_engine.py](tests/test_visualization_engine.py), [test_community_ecosystem.py](tests/test_community_ecosystem.py), [test_discord_native.py](tests/test_discord_native.py), [test_gamification.py](tests/test_gamification.py), [test_gamification_rpg.py](tests/test_gamification_rpg.py), [test_guild_quests.py](tests/test_guild_quests.py), [test_peer_kudos.py](tests/test_peer_kudos.py), [test_knowledge_base.py](tests/test_knowledge_base.py), [test_task_revisions.py](tests/test_task_revisions.py), [test_custom_fields.py](tests/test_custom_fields.py), [test_changelog.py](tests/test_changelog.py) |
| **Analytics, Reporting, Export, Realtime & Storage** | 7 | [test_analytics.py](tests/test_analytics.py), [test_data_portability.py](tests/test_data_portability.py), [test_html_export.py](tests/test_html_export.py), [test_task_history.py](tests/test_task_history.py), [test_weekly_retrospective.py](tests/test_weekly_retrospective.py), [test_realtime.py](tests/test_realtime.py), [test_storage.py](tests/test_storage.py) |
| **System-Wide & Gen 5 Regression Suites** | 4 | [test_gen5_bugfixes.py](tests/test_gen5_bugfixes.py), [test_system_bugfixes.py](tests/test_system_bugfixes.py), [test_system_bugfixes_2.py](tests/test_system_bugfixes_2.py), [test_system_bugfixes_3.py](tests/test_system_bugfixes_3.py) |

---

## 📂 Project File Structure Tree

```text
todo-list-bot-gen2/
├── main.py                         # App entrypoint, TodoBot, 32-cog loader & lifecycle hooks
├── requirements.txt                # Production Python dependencies (incl. discord.py, asyncpg, Pillow)
├── .env.example                    # Complete environment variable template
├── README.md                       # Gen 5.0 project documentation
├── .github/workflows/tests.yml     # CI pipeline (Python 3.11 & 3.14 compileall + pytest)
│
├── core/                           # Foundation Layer
│   ├── config.py                   # Typed dataclass settings loaded from environment
│   ├── database.py                 # Schema v48 engine (60 tables), LRU caches, BulkWriter
│   ├── security.py                 # RateLimiter, InputValidator, SQLi/XSS filter
│   └── theme.py                    # 10 preset themes, custom Hex palettes & guild branding
│
├── handlers/                       # Core Cogs, Interactive Help & Schedulers
│   ├── tasks_cog.py                # Personal tasks, /stats, /export, /digest, Context Menu
│   ├── task_views.py               # Persistent 5-row TaskActionView, modals & dropdowns
│   ├── settings_cog.py             # /setup, /lang, /help, /category, /theme, /settings, /admin
│   ├── reminders_cog.py            # 7 background loops (reminders, recurring, digest, retro, cleanup, janitor, DM)
│   ├── monitoring_cog.py           # /health, /errors, /cmdstats, /monitoring setup|status
│   ├── help_registry.py            # Zero-drift 190-command catalog & CommandTree parity auditor
│   └── help_ui.py                  # Interactive /help views, search modal & workflow playbooks
│
├── collaboration/                  # Shared Projects (27 cmds), RBAC, Forum Kanban & Events Sync
│   ├── cog.py, models.py, service.py, views.py
│   ├── forum_service.py            # Discord Forum Channel Kanban synchronization
│   └── events_service.py           # Discord Scheduled Events milestone/deadline sync
│
├── agile/                          # Gen 5: Sprints, Story Points, Epics, Retros & Planning Poker
│   └── cog.py, models.py, service.py, views.py
├── cpm_roadmap/                    # Gen 5: SQL Critical Path Method, Gantt Charts & Roadmaps
│   └── cog.py, cpm_engine.py, gantt_renderer.py, models.py, roadmap_service.py, views.py
├── time_tracking/                  # Gen 5: Stopwatch, Timesheets, Budgets & Burnout Shield
│   └── cog.py, models.py, service.py, views.py
├── automation/                     # Gen 5: ECA Workflow Rules, Escalations & SLA Engine
│   └── cog.py, engine.py, models.py, views.py
├── day_planner/                    # Gen 5: AI-Free Smart Daily Time-Blocker (/dayplan)
│   └── cog.py, optimizer.py, views.py
├── heuristics/                     # Gen 5: Pure-Python Levenshtein + Trigram Dedup Engine
│   └── dedup.py
├── visualization/                  # Gen 5: Pillow PNG Heatmaps, Sprint Charts & Sparklines
│   └── heatmap_renderer.py, service.py, sparklines.py, sprint_charts.py
├── focus/                          # Pomodoro + Gen 5 Virtual Voice Focus Rooms & PCM Chimes
│   └── cog.py, voice_service.py, audio_synth.py
├── standup/                        # Gen 5: Async Daily Standups & Scheduled Prompts
│   └── cog.py, models.py, service.py, views.py
├── discord_native/                 # Multi-Select /bulk & Gen 5 Reaction Triggers (📌/📝/✅)
│   └── bulk_cog.py, reaction_cog.py
├── gamification/                   # Streaks, Habits, Gen 5 RPG Levels & Vacation Mode
│   └── cog.py, service.py, rpg.py, vacation.py
├── quests/                         # Gen 5: Server Co-op Raid Quests
│   └── cog.py, models.py, service.py, views.py
├── kudos/                          # Gen 5: Peer Kudos & Gratitude Leaderboard
│   └── cog.py, models.py, service.py, views.py
├── knowledge_base/                 # Gen 5: Markdown Wiki Docs with PostgreSQL FTS
│   └── cog.py, models.py, service.py, views.py
├── custom_fields/                  # Gen 5: Dynamic JSONB Custom Meta-Fields (GIN)
│   └── cog.py, models.py, service.py, views.py
├── changelog/                      # Gen 5: Conventional-Commit Release Notes & Publisher
│   └── cog.py, models.py, service.py, views.py
├── federation/                     # Gen 5: Cross-Guild Project Federation
│   └── cog.py, models.py, service.py
├── assignments/                    # Gen 5: Multi-Assignees, Role Routing & All-Sign-Off
│   └── cog.py, models.py, service.py
├── privacy/                        # Gen 5: GDPR Data Erasure & Sentinel Anonymization
│   └── cog.py, models.py, service.py, views.py
├── recovery/                       # 30-Day Recycle Bin & Gen 5 Smart Janitor
│   └── cog.py, janitor.py, models.py, service.py, views.py
├── organization/                   # Eisenhower 4D Matrix & Saved Smart Filters
│   └── cog.py, models.py, service.py, views.py
├── history_reporting/              # Audit Trail, Gen 5 Git Diff Rollback, Retro, HTML & .zip Backup
│   └── backup.py, cog.py, models.py, service.py, views.py
├── routine_workflows/              # Templates, Dynamic Variables, DoD Templates & Auto-Routines
│   └── cog.py, dynamic_variables.py, models.py, service.py, views.py
├── search_recommendation/          # PostgreSQL FTS, Gen 5 Boolean Parser & Recommender
│   └── boolean_parser.py, cog.py, fts_engine.py, models.py, protocols.py, query_builder.py, recommendation.py, service.py, views.py
├── storage/                        # Supabase Storage REST File Attachments
│   └── client.py, cog.py, models.py, service.py, views.py
├── calendar_feed/                  # Private SHA-256 Tokenized iCalendar (.ics) Feeds
│   └── cog.py, service.py
├── task_import/                    # UTF-8 CSV / JSON Batch Importer
│   └── cog.py, service.py
├── analytics/                      # Supabase Edge Function Client & Sparkline Command
│   └── client.py, cog.py, models.py
├── task_features/                  # Task Comments & Progress % Modals/Views
│   └── service.py, views.py
├── recurrence/                     # Extended Recurrence Rules Engine
│   └── rules.py
├── realtime/                       # Supabase Realtime Phoenix WS & Debounced Tracker
│   └── client.py, dashboard_tracker.py, dispatcher.py, notifications.py, service.py
├── security_rls/                   # Optional PostgreSQL Row Level Security Adapter & SQL
│   ├── client.py, context.py, migration_runner.py
│   └── sql/                        # 01_rls_functions.sql … 04_rls_categories_attachments.sql
├── monitoring/                     # Non-Blocking Logs, Health Monitor, Error & Alert Engine
│   └── alert_dispatcher.py, commands_log.py, error_tracker.py, health_monitor.py, logger_setup.py
├── utils/                          # 9-Language Date Parser, Conflict Resolver & aiohttp Server
│   └── conflict_resolver.py, helpers.py, webserver.py
├── locales/                        # 9-Language Python Translation Modules
│   └── i18n.py, th.py, en.py, zh.py, ja.py, ko.py, es.py, ru.py, fr.py, de.py
├── supabase/functions/weekly-analytics/
│   └── index.ts, chart_builder.ts, discord_delivery.ts, types.ts, deno.json
└── tests/                          # 59 Automated Test Modules (781 test cases, 126 subtests)
```

---

## 📄 License

This project is released under the **MIT License**.

---

<div align="center">

**📝 To-Do List Discord Bot Gen 5.0**

*Engineered for agile teams and power users who demand speed, clarity, and reliability.*

[Report a Bug](https://github.com/Punk1107/todo-list-bot-gen2/issues) · [Request a Feature](https://github.com/Punk1107/todo-list-bot-gen2/issues)

</div>
