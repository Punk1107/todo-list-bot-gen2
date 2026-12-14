# 📝 To-Do List Discord Bot Gen 6.0

> **Self-Contained Enterprise Task Management, Agile/Scrum, CPM Roadmap, NativeFlow DAG Automation Studio (n8n-Style), Applied Mathematical & Operations Research Engine (34 Pure-Python Algorithms), HMAC-Signed Micro-Portal, OKR Goals & Habit Tracker 2.0, Monte Carlo Forecasting, Zero-API Local NLP (BM25+), 48kHz Synthetic PCM Focus Soundscapes, Gamification 3.0 & Pillow Visualization Studio**
>
> *Built with Python 3.11+ · `discord.py` 2.4+ · PostgreSQL (`asyncpg` Schema v64 · 117 Tables) · `aiohttp` Micro-Portal · `Pillow` Visualization Studio · Zero External AI/Workflow/Chart/FFmpeg Dependencies · 100% Pure In-Bot Python*

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://python.org)
[![discord.py](https://img.shields.io/badge/discord.py-2.4%2B-5865F2?logo=discord&logoColor=white)](https://discordpy.readthedocs.io)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Schema%20v64%20%C2%B7%20117%20Tables-336791?logo=postgresql&logoColor=white)](https://postgresql.org)
[![Extensions](https://img.shields.io/badge/Extensions-39%20Cogs%20Loaded-00B894)](main.py)
[![Commands](https://img.shields.io/badge/Commands-313%20in%20%2Fhelp-6C5CE7)](handlers/help_registry.py)
[![Gen 6.0](https://img.shields.io/badge/Gen%206.0-14%20Pillars%20%C2%B7%20133%20Features-FF6B6B)](README.md)
[![i18n](https://img.shields.io/badge/Languages-9%20(1%2C399%20Keys)-0984E3)](locales/)
[![Tests](https://img.shields.io/badge/Pytest-74%20Modules%20%C2%B7%201%2C035%20Passed-2ECC71)](tests/)

---

## 📑 Table of Contents

1. [✨ What's New in Gen 6.0 (14 Pillars · 133 Features)](#-whats-new-in-gen-60-14-pillars--133-features)
2. [🏗️ System Architecture & 39-Extension Module Map](#️-system-architecture--39-extension-module-map)
3. [🌍 Multi-Language Support (9 Languages · 1,399 Keys)](#-multi-language-support-9-languages--1399-keys)
4. [📚 Complete Command Directory (313 Commands in `/help`)](#-complete-command-directory-313-commands-in-help)
5. [🎛️ Interactive UI, Pillow Studio & Pure-Python Audio](#️-interactive-ui-pillow-studio--pure-python-audio)
6. [⚡ Performance, Caching & 24/7 Stability](#-performance-caching--247-stability)
7. [🔄 Background Automation, Schedulers (22 Loops) & Listeners](#-background-automation-schedulers-22-loops--listeners)
8. [🛡️ Security, Audit Integrity, RBAC, GDPR & RLS](#️-security-audit-integrity-rbac-gdpr--rls)
9. [🗄️ Database Schema History (Auto-Migrations `v1` ➔ `v64`)](#️-database-schema-history-auto-migrations-v1--v64)
10. [☁️ Local Self-Contained Analytics & Optional Supabase Integrations](#️-local-self-contained-analytics--optional-supabase-integrations)
11. [🌐 Embedded Async Webserver & HMAC-Signed Micro-Portal](#-embedded-async-webserver--hmac-signed-micro-portal)
12. [🚀 Installation & Setup Guide](#-installation--setup-guide)
13. [⚙️ Environment Variables Reference](#️-environment-variables-reference)
14. [🧪 Automated Test Suite (74 Modules · 1,035 Passed)](#-automated-test-suite-74-modules--1035-passed)
15. [📁 Project File Structure Tree](#-project-file-structure-tree)

---

## ✨ What's New in Gen 6.0 (14 Pillars · 133 Features)

**Gen 6.0** transforms the bot into a **100% self-contained productivity, automation, and quantitative operations platform** running completely inside a single Python process—with zero dependency on external LLM APIs, Deno Edge Functions, QuickChart, n8n servers, or FFmpeg.

| Dimension | Gen 1 / Gen 2 | Gen 3.0 (v20) | Gen 4.0 (v30) | Gen 5.0 (v48) | **Gen 6.0 (Current Production · v64)** |
|---|:---:|:---:|:---:|:---:|:---:|
| **Database Schema** | SQLite | PostgreSQL v20 | PostgreSQL v30 | PostgreSQL v48 · 60 Tables | **PostgreSQL v64 · 117 Tables** |
| **Loaded Extensions (`main.COGS`)** | 1–4 files | 11 Cogs | 16 Cogs | 32 Cogs | **39 Cogs (+7 Gen 6.0 Engines)** |
| **Commands in `/help`** | ~20 | ~65 | 107 | 190 | **313 Commands & Triggers (Zero-Drift)** |
| **Automation Engine** | Basic reminders | Recurrence | Routine Triggers | No-Code ECA + SLA | **NativeFlow DAG Studio (n8n-Style) + 5-Field Cron + 24/7 Autonomous Daemon** |
| **Analytics & Forecasting** | Basic counts | Edge Function | Weekly Retro | Pillow Charts + Burndown | **100% Local SQL + Pillow Studio + Monte Carlo 10k Sims + What-If DAG + EWMA/CUSUM** |
| **Intelligence & Search** | `LIKE` | Full-Text Search | Boolean + Dedup | Hybrid Protocols | **Pure-Python BM25+ / Char N-Gram / MinHash+LSH / Naive Bayes / Thompson Bandit** |
| **Applied Math Engine** | — | — | Heuristics | CPM Critical Path | **34 Pure-Python Math/OR/Graph/Stat Algorithms (`/optimize` 12 Commands)** |
| **Web Views & Feeds** | — | — | `.ics` Calendar | `/health` `/metrics` | **HMAC-Signed Micro-Portal (Kanban, Gantt, Status, SVG Graph, Invoice, Badges, Flow, RSS)** |
| **Focus & Audio** | — | Pomodoro | Persistent Focus | Voice Room + Chimes | **48kHz PCM Soundscapes (Brown/Pink/Binaural/Rain) + Co-Op Lobbies + AFK Guard** |
| **Goals, Habits & Study** | — | — | Streak Badges | Vacation Mode | **Multi-Tier OKR Goals (`/goal`) + Habit Tracker 2.0 (`/habit`) + SM-2+ Flashcards (`/study`)** |
| **Gamification** | — | Streaks | Badges | RPG + Quests + Kudos | **Boss Raids + Focus Coins `/shop` + Skill Trees + `/bounty` + `/league` + `/duel` + RPG Cards** |
| **Security & Governance** | Basic checks | Rate Limiter | RBAC + RLS | GDPR + Federation | **SHA-256 Hash-Chained Audit Ledger + Feature Flags + Peer Review + ADR + AST Sandbox** |
| **i18n Localization** | TH / EN | 9 Languages | 9 Languages | 9 Languages | **9 Languages · 1,399 Keys (100% Parity)** |
| **Automated Test Suite** | Minimal | ~200 | 321 tests | 59 Modules (781+) | **74 Test Modules · 1,035 Passed (126 Subtests)** |

### 🚀 Gen 6.0 Highlights across All 14 Pillars (133 Features)

- **Pillar 1 — Local Self-Contained Analytics (`analytics/`)**: Replaced external Edge Function/QuickChart dependency with 100% local SQL + Pillow PNG (`/analytics snapshot`, automated `/analytics weekly`, 24-Hour Polar Rose `/analytics peak-hours` via Cosinor Harmonic Regression, Cycle/Lead Time Control Chart `/analytics flow` via Streaming $P^2$ + MAD).
- **Pillar 2 — Monte Carlo Forecasting & What-If Engine (`forecasting/`)**: 10,000-run Pure-Python Monte Carlo Sprint Simulator (`/forecast simulate` with PERT Beta + Absorbing Markov Chain + Brier Score), non-destructive DAG slippage simulator (`/forecast what-if`), EWMA/Holt–Winters/Kalman/CUSUM Scope Creep Detector (`/forecast drift`), Cross-Project Workload Contention (`/workload contention`), and Smart Deadline Negotiator (`/forecast suggest-due`).
- **Pillar 3 — Zero-API Local NLP, BM25+ & Heuristics (`search_recommendation/`, `heuristics/`)**: Pure-Python Thai/English word + char 3/4-gram Okapi BM25+ & RRF semantic search (`/search mode:semantic`), Local Knowledge Base Passage Q&A (`/doc ask`), MinHash+LSH Duplicate Merge Wizard (`/bulk merge`), Deterministic Shorthand Quick-Parser (`/quick`), Message Context Menu `Extract Action Items`, Multinomial Naive Bayes Tag/Category Auto-Suggester, and MWU/Thompson Sampling Recommendation Re-Balancer (`/recommend rebalance`).
- **Pillar 4 — Pure In-Process `aiohttp` Micro-Portal (`portal/`)**: HMAC-SHA256 15-minute signed self-contained HTML5/CSS3/Inline-SVG web views with zero CDN: Kanban & Gantt Board (`/portal board`), Guild Status Page (`/portal status`), Interactive SVG Dependency Mindmap (`/portal graph` with PageRank + Louvain), Atom/RSS Feed (`/portal rss`), Printable Client Invoice (`/portal invoice`), and Live SVG Status Badges (`/portal badge`).
- **Pillar 5 — Synthetic Ambient PCM Soundscapes & Co-Op Focus (`focus/`)**: Zero-FFmpeg 48kHz stereo PCM ring-buffer generator (Brownian/Pink Noise, 40Hz Gamma / 10Hz Alpha Binaural Beats, Stochastic Raindrops via `/focus ambient`), Synchronized Co-Working Pomodoro Lobbies with +25% Co-Op EXP (`/focus lobby`), Flow-State Auto-Extend (`+15m`), Adaptive Focus Profiles (`/focus profile`), Distraction Log & Voice AFK Guard (`/focus guard`), and Deep-Work Hour Milestones.
- **Pillar 6 — Multi-Tier OKRs & Habit Tracker 2.0 (`goals_habits/`)**: Objectives & Key Results (`/goal`) with OLS Trajectory & Auto-Linked Live Telemetry (`/goal link`), Dedicated Positive/Negative Micro-Habit Tracker (`/habit`) with Habit Stacking Chains (`/habit stack`), Grace Tokens (`/habit skip`), 30-Day Heatmap Calendar PNG (`/habit calendar`), and Quarterly/Yearly Productivity Wrapped Poster (`/analytics wrapped`).
- **Pillar 7 — Gamification 3.0 (`gamification/`, `quests/`)**: Turn-Based Guild Boss Raids with HP Phases & Weakness Crits (`/quest boss`), Focus Coins Economy with Logistic Anti-Inflation & Shapley Credit (`/shop`), 4-Path RPG Talent Skill Tree (`/rpg talents`), Procedural Daily/Weekly Bounties (`/bounty`), 5-Division Seasonal Leagues with Wilson Lower Bound (`/league`), Discord Trophy Role Auto-Sync, RPG Character Card PNG (`/rpg card`), and Opt-In Productivity Duels with Elo/Glicko-2 (`/duel`).
- **Pillar 8 — Advanced Pillow Visualization Studio (`visualization/`)**: Eisenhower 2×2 Visual Matrix Poster with WSJF & Pareto Frontier (`/matrix image:True`), Kanban Swimlane Snapshot PNG with Little's Law WIP Limits, 6-Axis Productivity Radar Chart (`/stats radar`), Topological DAG & Critical Path PNG (`/roadmap graph`), and Team Capacity vs Load Chart with Jain's Fairness & Gini Coefficient (`/workload chart`).
- **Pillar 9 — Engineering & Knowledge Governance (`knowledge_base/`, `study/`)**: Wiki `[[slug]]` Backlinks & Knowledge Graph PNG (`/doc graph`), Document Revision History & Diff Rollback (`/doc history`), Role-Gated Peer Review (`In_Review` + Request Changes), Architecture Decision Records & Automated Incident Postmortems (`/decision`), SM-2+ Spaced Repetition Flashcards (`/study`), Threaded Task Comments with `@mention` DM Ping, and Onboarding Handbook Auto-DM.
- **Pillar 10 — Hyper-Automation 2.0 & Data Interchange (`automation/`, `task_import/`)**: Pure-Python 5-Field Cron Parser (`/automation cron`), Multi-Step Chained Actions & Execution Logs, Bidirectional `.ics` Calendar Importer (`/import format:ics`), Markdown Checklist Bulk Import/Export (`/import format:markdown`), Reusable Project Blueprint Cloner (`/blueprint`), Business-Hours & Guild Holiday SLA Calendar (`/sla holidays`), and Dependency Predecessor-to-Successor Auto Handoff.
- **Pillar 11 — Cryptographic Audit Integrity & Operations (`monitoring/`, `core/feature_flags.py`, `recovery/`)**: Tamper-Evident SHA-256 Hash-Chained Audit Ledger (`/admin audit-verify`), Full `.zip` Backup Bundle Dry-Run & Restore (`/admin restore-bundle`), Archive Time-Travel Search & Unarchive (`/history archive`), Per-Guild Modular Feature Flags (`/admin modules`), and Live Query Profiler & Cache Telemetry Dashboard (`/monitoring profiler`).
- **Pillar 12 — Discord UI/UX Polish & Command Macros (`discord_native/ux_cog.py`)**: Personal & Guild Multi-Step Command Macros (`/macro`), WSJF-Ranked Triage Inbox (`/inbox`), Ranked-Choice (IRV) / Schulze Condorcet / Bradley–Terry Consensus Polls (`/vote`), Timezone-Aware Quiet Hours / DND Queue (`/settings dnd`), and Cross-Guild Unified "My Workspace" Hub (`/my`).
- **Pillar 13 — NativeFlow DAG Workflow Automation Studio (`native_flow/`)**: Self-contained n8n-style node-based DAG automation engine (`/flow` + `/portal flow`) with Discord Gateway/Internal Bus/Cron Triggers, IF/Switch/Filter/Router/SplitInBatches/Aggregate/Merge nodes, Safe Pure-Python `ast.parse()` Expression Sandbox (`{{ $json.* }}`), Durable Wait & Human-in-the-Loop Approval Gates, Sub-Workflows, Jitter Retry + Dead-Letter Queue Replay, Dry-Run Step Debugger + Trace PNG, Static Kahn/Tarjan & Zero-Trust Capability Manifest Validator, 12 One-Click Blueprints, and 24/7 Autonomous Priority-Queue Daemon.
- **Pillar 14 — Applied Mathematical, Statistical & Operations Research Engine (`math_engine/`)**: 34 Pure-Python algorithms (`/optimize` 12 commands) embedded across all pillars—WSJF, 0–1 Knapsack DP & Moore–Hodgson, PERT Beta, Little's Law & Erlang-C, Bayesian Bias Calibrator, Holt–Winters, MAD & Page's CUSUM, Shannon Entropy, Jain's Fairness & Gini, Hungarian $O(n^3)$ Assignment, PageRank & Brandes Betweenness, BM25+ & RRF, MinHash+LSH, OLS, Wilson Score, Elo/Glicko-2, SM-2+, Cosinor Regression, Streaming $P^2$, AIMD/Token Bucket, Absorbing Markov Chain, Thompson/UCB1 Bandit, Kalman Filter, Kaplan–Meier Survival, Shapley Value, KL/JS Divergence, Poisson Buffer, Schulze Condorcet, Louvain Modularity, Spearman Rank, Brier Score, Pareto Frontier, Count-Min Sketch, and Nelder–Mead Auto-Tuner.

---

## 🏗️ System Architecture & 39-Extension Module Map

```mermaid
flowchart TB
    subgraph Discord["Discord Gateway & Slash Command Tree (313 Commands in /help)"]
        direction LR
        Slash["Slash Commands & Groups"]
        CtxMenu["Context Menus (Add to To-Do / Extract Action Items)"]
        Reactions["Reaction Capture (📌 📝 ✅)"]
        Voice["Voice Focus Rooms & 48kHz PCM Soundscapes"]
        Gateway["NativeFlow Gateway Event Listeners (12 Total)"]
    end

    subgraph Cogs["39 Loaded Extensions (main.COGS)"]
        direction TB
        CoreCogs["Core & UX: tasks · settings · reminders · monitoring · bulk · reaction · ux_cog (macro/inbox/vote/my)"]
        TeamCogs["Team & Agile: collaboration · agile · cpm_roadmap · standup · time_tracking · assignments · federation"]
        IntelCogs["Intelligence & Math: search_recommendation (BM25+) · analytics · forecasting (Monte Carlo) · math_engine (34 Algos)"]
        FlowCogs["Automation & Portal: native_flow (DAG Studio) · automation (ECA/Cron/SLA) · routine_workflows · portal (HMAC Web)"]
        EngageCogs["Goals & Gamification: focus (PCM/Lobby) · day_planner · goals_habits (OKR/Habits) · study (SM-2+) · gamification · quests · kudos"]
        DataCogs["Knowledge & Ops: knowledge_base (Wiki/ADR) · changelog · storage · custom_fields · organization · history_reporting · task_import · calendar_feed · recovery · privacy"]
    end

    subgraph Engines["In-Process Pure-Python Compute & Rendering"]
        direction LR
        Pillow["Pillow Studio (11 Renderers via to_thread)"]
        Audio["48kHz Stereo PCM Synth (0 FFmpeg)"]
        MathCore["Math & OR Core (Pure Python stdlib)"]
        ASTSandbox["NativeFlow AST Sandbox + Zero-Trust Validator"]
    end

    subgraph DataLayer["Data, Caching, Audit & Realtime Layer"]
        direction TB
        Caches["True LRU Caches (UserCache · StatsCache · QueryCache / 117 Tables)"]
        DB["asyncpg Pool · Schema v64 · 117 Tables · _audit_lock + SHA-256 Ledger"]
        Bulk["Bounded BulkWriter (500ms) + 22 @tasks.loop Schedulers"]
        OptSupa["Optional Supabase: Realtime CDC · Storage (Attachments)"]
    end

    subgraph Web["Embedded aiohttp Micro-Portal & Ops Server"]
        direction LR
        PortalRoutes["/portal/board · /status · /graph · /invoice · /flow"]
        FeedRoutes["/feed/{token}.xml · /calendar/{token}.ics · /badge/{token}/{metric}.svg"]
        OpsRoutes["/health · /ready · /metrics (Prometheus)"]
    end

    Discord --> Cogs
    Cogs --> Engines
    Cogs --> DataLayer
    Cogs --> Web
    Web --> DataLayer
```

### 39 Loaded Extensions & Core Support Modules

| Domain | Extension / Directory | Key Responsibilities |
|---|---|---|
| **Core Tasks & UX** | [handlers/tasks_cog.py](handlers/tasks_cog.py) · [handlers/task_views.py](handlers/task_views.py) | Personal tasks, 5-row `TaskActionView`, `/done`, `/quick`, `Extract Action Items`, offline HTML/CSV/ZIP export |
| **Settings & Help** | [handlers/settings_cog.py](handlers/settings_cog.py) · [handlers/help_registry.py](handlers/help_registry.py) | `/setup`, `/lang`, `/settings dnd`, custom Hex themes, zero-drift `/help` (313 commands, 12 categories), `/admin` (audit-verify, restore-bundle, modules, janitor) |
| **Reminders & Janitor** | [handlers/reminders_cog.py](handlers/reminders_cog.py) | 8 background loops: reminders, recurring renewal, DM thresholds, daily digest, weekly retro, cache cleanup, DND flush, Smart Janitor + retention pruning |
| **Monitoring & Profiler** | [handlers/monitoring_cog.py](handlers/monitoring_cog.py) · [monitoring/](monitoring/) | `/health`, `/errors`, `/cmdstats`, `/monitoring profiler` (Streaming $P^2$ latency, Count-Min Sketch, QueryCache hit/miss, AIMD), SHA-256 Audit Ledger |
| **Discord Native UX** | [discord_native/bulk_cog.py](discord_native/bulk_cog.py) · [reaction_cog.py](discord_native/reaction_cog.py) · [ux_cog.py](discord_native/ux_cog.py) | `/bulk` (done/snooze/delete/merge), reaction capture, `/macro`, `/inbox` (WSJF triage), `/vote` (IRV/Schulze/Bradley–Terry), `/my` unified hub |
| **Collaboration & RBAC** | [collaboration/cog.py](collaboration/cog.py) · [assignments/cog.py](assignments/cog.py) · [federation/cog.py](federation/cog.py) | Shared projects, Kanban, 3-role 6-permission RBAC, Peer Review (`In_Review`), Forum/Scheduled Event sync, multi-assignee sign-off, Cross-Guild Federation |
| **Agile & CPM Roadmap** | [agile/cog.py](agile/cog.py) · [cpm_roadmap/cog.py](cpm_roadmap/cog.py) · [standup/cog.py](standup/cog.py) | Epics, Story Points, Sprints, Burndown/CFD/Velocity charts, CPM Critical Path, Milestones, Gantt PNG/ASCII, Daily Standups |
| **Focus & Time** | [focus/cog.py](focus/cog.py) · [time_tracking/cog.py](time_tracking/cog.py) · [day_planner/cog.py](day_planner/cog.py) | Durable Pomodoro, Voice Focus Rooms, 48kHz PCM Ambient Soundscapes, Co-Op Lobbies, Stopwatch, Workload Capacity & Contention, Knapsack `/dayplan` |
| **Analytics & Forecast** | [analytics/cog.py](analytics/cog.py) · [forecasting/cog.py](forecasting/cog.py) · [visualization/](visualization/) | 100% local SQL + Pillow snapshots, 24h Peak-Hours Polar Rose, Flow Control Chart, Wrapped Poster, Monte Carlo 10k Sims, What-If DAG, EWMA/CUSUM Drift |
| **Local NLP & Search** | [search_recommendation/cog.py](search_recommendation/cog.py) · [heuristics/](heuristics/) | FTS + Boolean + Pure-Python BM25+ / Char N-Gram semantic search, MinHash+LSH dedup/merge, Naive Bayes tag suggester, Adaptive MWU/Bandit `/recommend` |
| **NativeFlow & Automation** | [native_flow/cog.py](native_flow/cog.py) · [automation/cog.py](automation/cog.py) · [routine_workflows/cog.py](routine_workflows/cog.py) | n8n-style DAG Workflow Studio (`/flow`, AST sandbox, Wait/Approval, DLQ, 12 Blueprints, 24/7 Daemon), ECA rules, 5-Field Cron, Business-Hours SLA, Routine triggers |
| **Applied Math Engine** | [math_engine/cog.py](math_engine/cog.py) | 34 Pure-Python math/OR/graph/stat engines exposed via `/optimize` (12 commands) + 6h self-calibration loop |
| **Micro-Portal & Feeds** | [portal/cog.py](portal/cog.py) · [calendar_feed/cog.py](calendar_feed/cog.py) · [utils/webserver.py](utils/webserver.py) | HMAC-signed Kanban/Gantt, Status Page, Interactive SVG Graph, Client Invoice, Live SVG Badges, Flow Canvas, Atom/RSS & `.ics` feeds, Prometheus `/metrics` |
| **Goals, Habits & Study** | [goals_habits/cog.py](goals_habits/cog.py) · [study/cog.py](study/cog.py) | Multi-Tier OKR Goals with auto-linked live telemetry, Habit Tracker 2.0 (stacking, grace tokens, 30d calendar PNG), SM-2+ Spaced Repetition Flashcards |
| **Gamification 3.0** | [gamification/cog.py](gamification/cog.py) · [quests/cog.py](quests/cog.py) · [kudos/cog.py](kudos/cog.py) | RPG Levels, 4-Path Talent Trees, Character Card PNG, Turn-Based Boss Raids, Focus Coins `/shop`, `/bounty`, Seasonal `/league`, Elo `/duel`, Kudos, Streaks & Vacation |
| **Knowledge & Data Ops** | [knowledge_base/cog.py](knowledge_base/cog.py) · [changelog/cog.py](changelog/cog.py) · [storage/cog.py](storage/cog.py) · [custom_fields/cog.py](custom_fields/cog.py) · [organization/cog.py](organization/cog.py) · [history_reporting/cog.py](history_reporting/cog.py) · [task_import/cog.py](task_import/cog.py) · [recovery/cog.py](recovery/cog.py) · [privacy/cog.py](privacy/cog.py) | Markdown Wiki with `[[slug]]` backlinks, Knowledge Graph PNG, Revision Diff/Rollback, `/doc ask` Q&A, `/decision` ADR/Postmortem, Changelogs, Attachments, Custom JSONB Fields, Templates/Checklists/Matrix, CSV/JSON/ICS/Markdown Import, `/blueprint`, Recycle Bin & Archive Search, GDPR Erasure |
| **Core Infrastructure** | [core/](core/) · [locales/](locales/) · [realtime/](realtime/) · [recurrence/](recurrence/) · [security_rls/](security_rls/) · [task_features/](task_features/) | `asyncpg` Schema v64 + LRU caches, Feature Flags, Security/Rate Limiter, 9-language i18n, Optional Realtime CDC, Recurrence rules, Optional RLS scripts |

---

## 🌍 Multi-Language Support (9 Languages · 1,399 Keys)

Every user sets their preferred language independently via `/lang`. All **9 locale modules** maintain **100% key parity (1,399 keys each)** enforced by [tests/test_locales.py](tests/test_locales.py), alongside multilingual natural-language date parsing in [utils/helpers.py](utils/helpers.py).

| Code | Language | Native Name | Locale File |
|:---:|---|---|---|
| `th` | Thai *(Default)* | ภาษาไทย | [locales/th.py](locales/th.py) |
| `en` | English | English | [locales/en.py](locales/en.py) |
| `zh` | Chinese (Simplified) | 简体中文 | [locales/zh.py](locales/zh.py) |
| `ja` | Japanese | 日本語 | [locales/ja.py](locales/ja.py) |
| `ko` | Korean | 한국어 | [locales/ko.py](locales/ko.py) |
| `es` | Spanish | Español | [locales/es.py](locales/es.py) |
| `ru` | Russian | Русский | [locales/ru.py](locales/ru.py) |
| `fr` | French | Français | [locales/fr.py](locales/fr.py) |
| `de` | German | Deutsch | [locales/de.py](locales/de.py) |

---

## 📚 Complete Command Directory (313 Commands in `/help`)

> Every entry below is **auto-verified against `handlers/help_registry.py`** (zero-drift test in [tests/test_help_system.py](tests/test_help_system.py)). Parameters marked with `*` are required.

### 1. Core Tasks & Quick Capture (21)

<details>
<summary><strong>View all 21 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/add` | Personal | `task` `deadline` `priority` | Create a new personal task (supports modal or instant quick-add with deadline & priority). |
| `/list` | Personal | — | View all your tasks with status filtering, pagination, and interactive quick-action dropdown. |
| `/today` | Personal | — | View tasks due today with urgency indicators and quick-complete actions. |
| `/overdue` | Personal | — | List overdue tasks requiring immediate attention with one-click snooze/done. |
| `/digest` | Personal | — | Display your interactive daily task briefing (today + upcoming + overdue count). |
| `/task` | Personal | `task_id*` | Inspect full details of a task by ID (subtasks, checklist, dependencies, tags, and action buttons). |
| `/done` | Personal | `task_id*` `force` | Mark a task completed (awards EXP/streak; use `force` if bypassing blockers). |
| `/delete` | Personal | `task_id*` | Move a task to Recycle Bin (recoverable via `/trash` or `/restore` within retention window). |
| `/pin` | Personal | `task_id*` | Pin an important task so it stays anchored at the top of your task lists. |
| `/unpin` | Personal | `task_id*` | Remove pin from a previously pinned task. |
| `/recurring` | Personal | `task_id*` `interval*` `every` `days_of_month` | Configure automatic recurrence on a task with a deadline (daily, weekly, monthly, or specific days). |
| `/bulk done` | Personal | — | Select multiple personal open tasks and mark all of them completed at once. |
| `/bulk snooze` | Personal | — | Select multiple personal open tasks and postpone their deadlines by 1 day. |
| `/bulk delete` | Personal | — | Select multiple personal tasks and delete them together with confirmation safety. |
| `/bulk merge` | Personal | `source_id*` `target_id*` | Atomically merge a duplicate task into a target task (transfers subtasks, checklists, comments, files, time logs) and trash the duplicate. |
| `/quick` | Personal | `text*` `project_id` | Deterministic shorthand quick-parser (!p0..7, @date, #tags, ~duration, +sprint/+epic, // batch up to 10 tasks). |
| `Add to To-Do` | Personal | — | Right-click any Discord message -> Apps -> `Add to To-Do` to turn it into a task with jump link. |
| `Extract Action Items` | Personal | — | Right-click any Discord message -> Apps -> `Extract Action Items` to parse bullets, mentions & deadlines into selectable tasks. |
| `reactions` | Personal | — | React `📌` or `📝` on any message to capture it as a task; react `✅` on bot embeds to complete immediately. |
| `/inbox` | Personal | `all_servers` | Open the WSJF-ranked Triage & Clarification Inbox for incomplete tasks with 1-click quick actions. |
| `/my` | Personal | — | Open your Cross-Guild Unified 'My Workspace' Hub (all tasks, federated projects, timers, focus, habits, bounties). |

</details>

---

### 2. Organize, Templates & Fields (50)

<details>
<summary><strong>View all 50 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/category list` | Personal | — | List all default and custom categories with task counts. |
| `/category add` | Personal | — | Create a new custom task category via modal with custom emoji. |
| `/category remove` | Personal | `category_id*` | Delete one of your custom categories (tasks keep running with category cleared). |
| `/matrix` | Server | `project_id` `image` | Plot tasks onto the 4-quadrant Eisenhower Matrix (Urgent vs Important) with optional WSJF + Pareto PNG poster. |
| `/filter save` | Personal | `name*` `tags` `min_priority` `max_priority` `status` `project_id` `due_within_days` `sort_by` | Save reusable filter criteria (tags, priority range, status, project, due window) as a Smart List. |
| `/filter use` | Personal | `name*` | Run one of your saved Smart List filters immediately. |
| `/filter list` | Personal | — | View all Smart List filters you have saved. |
| `/filter delete` | Personal | `name*` | Delete a saved Smart List filter by name. |
| `/checklist view` | Personal | `task_id*` | Open interactive Definition of Done (DoD) checklist buttons for a task. |
| `/checklist add` | Personal | `task_id*` `title*` | Add a Definition of Done checklist item to an existing task. |
| `/checklist apply` | Personal | `task_id*` `template*` | Apply a saved or built-in DoD checklist template to a task in one command. |
| `/checklist templates` | Personal | — | Browse built-in, server-shared, and personal DoD checklist templates. |
| `/checklist save-template` | Server | `name*` `task_id` `items` `shared` | Save checklist items from a task or manual list as a reusable DoD template. |
| `/checklist delete-template` | Personal | `name*` | Delete one of your saved DoD checklist templates. |
| `/template list` | Personal | — | List all built-in and custom task workflow templates. |
| `/template view` | Personal | `name*` | Inspect a task template's subtasks, defaults, and checklist before using it. |
| `/template use` | Personal | `name*` | Instantiate a parent task and all preset subtasks from a template in 1 click. |
| `/template create` | Personal | — | Create a new reusable task + subtasks template via modal. |
| `/template from-task` | Personal | `task_id*` `name*` | Convert an existing task and its subtasks directly into a reusable template. |
| `/template delete` | Personal | `name*` | Delete a custom task template you created. |
| `/field create` | Project | `project_id*` `label*` `field_type*` `options` `key` `required` | Define a custom JSONB metadata field (dropdown, text, number, or date) on a project. |
| `/field list` | Project | `project_id*` | List all custom metadata fields configured for a project. |
| `/field set` | Project | `task_id*` `field_key` `value` | Set or update a custom metadata field value on a task. |
| `/field filter` | Project | `project_id*` `field_key*` `value*` | Query project tasks matching a custom field value using JSONB GIN indexing. |
| `/field delete` | Project | `project_id*` `field_key*` | Remove a custom field definition from a project. |
| `/macro create` | Personal | `name*` `scope` `title_template` `priority` `tags` `deadline_expr` `project_id` `attach_active_sprint` `dod_template` `assign_role` `description` | Create or update a personal or server multi-step command macro (task + tags + active sprint + DoD + role). |
| `/macro run` | Personal | `name*` `args` | Execute a saved command macro with shorthand key:value arguments (e.g. title:"DB Lock" due:tomorrow). |
| `/macro list` | Personal | — | List your personal command macros and any shared macros configured in this server. |
| `/macro info` | Personal | `name*` | Inspect all configured steps and usage count for a saved command macro. |
| `/macro delete` | Personal | `name*` `scope` | Delete a saved personal macro (or guild macro if you are the creator or server admin). |
| `/flow create` | Server | `name*` `trigger_type` `trigger_config` `priority_tier` `business_hours_only` | Create a new n8n-style NativeFlow DAG workflow with a trigger (event, 5-field cron, Discord, Pub/Sub signal, or manual). |
| `/flow view` | Server | `workflow_id*` | Render a workflow's Directed Acyclic Graph (DAG) as a high-contrast Pillow PNG with validator status. |
| `/flow add-node` | Server | `workflow_id*` `node_id*` `kind*` `name*` `config_json` `retry_max` `continue_on_fail` | Add a typed node (IF, Switch, Filter, Set, Aggregate, Merge, Wait, Approval, Task, Discord, WSJF, Hungarian, Utility, Saga) to a workflow. |
| `/flow connect` | Server | `workflow_id*` `source_id*` `target_id*` `source_port` | Connect two DAG nodes via named ports (main, true, false, approved, rejected, timeout, error, case_0..7) with Kahn/Tarjan cycle checking. |
| `/flow toggle` | Server | `workflow_id*` `active*` | Activate or pause a workflow after running the Static DAG, AST Sandbox, and Zero-Trust Capability Manifest pre-flight validator. |
| `/flow list` | Server | — | List all NativeFlow workflows in this server with status, priority tier, version, run count, and autopilot badges. |
| `/flow delete` | Server | `workflow_id*` | Permanently delete a NativeFlow workflow and its snapshots. |
| `/flow test` | Server | `workflow_id*` `mock_payload_json` | Run the interactive Dry-Run Step Debugger (Zero DB side effects) with per-node ms timings and a color-coded Trace PNG. |
| `/flow runs` | Server | `workflow_id*` | Inspect recent execution runs, trigger sources, statuses, and error summaries for a workflow. |
| `/flow replay` | Server | `dlq_id` | View pending Dead-Letter Queue (DLQ) failures or 1-click replay a failed payload after resolving its root cause. |
| `/flow versions` | Server | `workflow_id*` `rollback_to` | Inspect immutable workflow version snapshots, structural node/edge diffs, and 1-click rollback. |
| `/flow templates` | Server | `template_key` | Browse and 1-click deploy 12 built-in zero-third-party workflow blueprints (SLA Guardian, Bug Triage, Onboarding, Saga, etc.). |
| `/flow export` | Server | `workflow_id*` | Export a workflow as a sanitized portable `.flow.json` file (server-specific channel/role/project IDs stripped). |
| `/flow import` | Server | `file*` `channel` `project_id` | Import a `.flow.json` workflow blueprint with automatic channel/project remapping and DAG validation. |
| `/flow publish-trigger` | Server | `workflow_id*` `panel_type` `title` `button_label` | Publish a persistent Discord Button or Modal Form Trigger Panel into the current channel (survives bot restarts). |
| `/flow stats` | Server | `workflow_id*` | View per-node P50/P95 latency telemetry (Streaming P²), error ratios, and a color-coded Bottleneck Heatmap PNG. |
| `/flow pin` | Server | `workflow_id*` `payload_json` `run_id` `name` | Pin real payload data from a past run (or custom JSON) as a reusable Mock Fixture (n8n Pin Data). |
| `/flow assert` | Server | `workflow_id*` `expression` `fixture_name` | Add and run deterministic regression assertions against pinned fixtures before activating a workflow. |
| `/flow quick` | Server | `spec*` `name` `activate` | Synthesize a validated DAG workflow directly from Thai or English shorthand (0% LLM, deterministic parser). |
| `/flow autopilot` | Admin | — | Open the 24/7 Zero-CLI Autonomous Control Panel to toggle self-running Guild Autopilot Packs & run instant self-healing. |

</details>

---

### 3. Projects, Teams & Federation (48)

<details>
<summary><strong>View all 48 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/project create` | Server | `priority` | Create a new shared team project in this server via modal. |
| `/project list` | Server | `status` | Browse all shared projects in this server with interactive dashboard selector. |
| `/project view` | Project | `project_id*` | Open a project's live dashboard (progress bar, stats, members, recent tasks). |
| `/project board` | Project | `project_id*` `swimlane` | Open interactive Kanban board for a project with optional swimlane grouping. |
| `/project add-task` | Project | `project_id*` `priority` `is_private` | Add a new task directly into a shared project (supports private visibility option). |
| `/project complete-task` | Project | `project_id*` `task_id*` | Mark a specific task inside a project as completed. |
| `/project my-tasks` | Server | — | Show all project tasks assigned to you in this server. |
| `/project add-member` | Project | `project_id*` `user*` `role` | Add a Discord member directly to a project with a chosen RBAC role. |
| `/project members` | Project | `project_id*` | View and manage project members interactively. |
| `/project permissions` | Project | `project_id*` | Manage fine-grained role permissions within a project. |
| `/project activity` | Project | `project_id*` | View the real-time activity feed and audit trail for a project. |
| `/project set-channel` | Project | `project_id*` `channel*` | Bind a Discord text channel to receive real-time project updates and alerts. |
| `/project set-priority` | Project | `project_id*` `priority*` | Update the overall priority level of a project. |
| `/project set-private` | Project | `project_id*` `task_id*` `is_private*` | Toggle whether a specific project task is private (assignee/admin only) or shared. |
| `/project config-wip` | Project | `project_id*` `limit*` | Configure Kanban Work-In-Progress (WIP) limit for `In Progress` tasks (`0` = unlimited). |
| `/project assign-role` | Project | `project_id*` `task_id*` `role*` | Quick-assign a project task to a Discord Role directly within `/project`. |
| `/project dependency-add` | Project | `project_id*` `task_id*` `blocked_by_task_id*` | Declare that `task_id` cannot finish/start until `blocked_by_task_id` completes (cycle-safe). |
| `/project dependency-remove` | Project | `project_id*` `task_id*` `blocked_by_task_id*` | Remove a blocker dependency between two project tasks. |
| `/project workload` | Project | `project_id*` | Summarize active project tasks grouped by member, role, and unassigned queue. |
| `/project gantt` | Project | `project_id*` `view_mode` | Render a visual Gantt timeline chart with task durations and dependency arrows. |
| `/project critical-path` | Project | `project_id*` | Compute the Critical Path (CPM) in pure SQL to pinpoint zero-slack bottleneck tasks. |
| `/project forum-mode` | Project | `project_id*` `forum_channel*` | Turn a Discord Forum Channel into a synchronized Kanban Task Board. |
| `/project sync-events` | Project | `project_id*` | Sync milestones and critical P6/P7 deadlines to native Discord Scheduled Events. |
| `/project archive` | Project | `project_id*` `action` | Archive or restore a completed project. |
| `/project budget set` | Project | `project_id*` `amount*` `currency` | Set total allocated budget and currency for a project. |
| `/project budget rate` | Project | `project_id*` `member*` `hourly_rate*` | Set hourly billing rate for a project member. |
| `/project budget view` | Project | `project_id*` | View burn vs budget report calculated from billable time entries. |
| `/assign users` | Server | `task_id*` `users*` `mode` | Assign multiple team members to a task with First-Wins or All-Must-Sign-Off rule. |
| `/assign role` | Server | `task_id*` `role*` `mode` | Assign an entire Discord Role to a task so everyone in that role sees and shares it. |
| `/assign mode` | Server | `task_id*` `mode*` | Switch completion rule between `first` (First Finisher Wins) and `all` (All-Must-Sign-Off). |
| `/assign signoff` | Server | `task_id*` | Sign off your portion of a shared All-Must-Sign-Off task. |
| `/assign review-rule` | Server | `task_id*` `role` `require_lead` `min_approvals` | Configure a Role-Gated Peer Review policy (QA Role or Lead + min approvals) on a task. |
| `/assign review` | Server | `task_id*` | Open the Peer Review panel to Submit (In_Review), Approve, or Request Changes (bounces to In_Progress). |
| `/assign remove` | Server | `task_id*` `user*` | Remove a specific assignee from a shared task. |
| `/workload capacity` | Server | `project_id` `member` | Inspect team weekly capacity and Burnout Shield alerts across a project or member. |
| `/workload assign` | Server | `task_id*` `member*` `project_id` | Assign a task with real-time Burnout Shield capacity warning if overloaded. |
| `/workload set-hours` | Personal | `hours*` | Configure your personal weekly availability hours used by Burnout Shield. |
| `/workload contention` | Personal | `days` `member` | Detect 7-14 day cross-project & federated workload bottlenecks using Bayesian Bias and Poisson Interrupt Buffers. |
| `/workload chart` | Project | `project_id` | Render a Team Capacity vs Assigned Load PNG chart with 100% Burnout Threshold, Jain's Fairness Index, and Gini Coefficient. |
| `/federation link` | Project | `project_id*` `target_guild_id*` `default_role` | Generate a cross-guild invite code to share a project with another Discord server. |
| `/federation accept` | Server | `code*` `channel` | Accept a cross-guild project federation invite code inside the target server. |
| `/federation list` | Project | `project_id*` | List all Discord servers currently federated with a project. |
| `/federation set-channel` | Server | `project_id*` `channel*` | Configure this server's notification channel for live federated project updates. |
| `/federation unlink` | Project | `project_id*` `target_guild_id` | Revoke or leave a cross-guild federation link for a project. |
| `/vote create` | Server | `title*` `options*` `mode` `role_weights` `duration_hours` | Create a weighted consensus poll supporting Schulze Condorcet + Bradley–Terry, IRV, or Impact-vs-Effort. |
| `/vote results` | Server | `poll_id*` | Inspect detailed mathematical results (Schulze Beatpath, Bradley–Terry MLE, IRV rounds, or Impact-Effort ROI). |
| `/vote close` | Server | `poll_id*` | Close an active consensus poll and publish the finalized winning outcome. |
| `/vote list` | Server | — | List open and recent consensus polls in this server. |

</details>

---

### 4. Agile, Sprints & Roadmaps (23)

<details>
<summary><strong>View all 23 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/sprint create` | Project | `project_id*` `name*` `duration` `goal` | Create a new Agile Sprint with name, duration, and sprint goal. |
| `/sprint start` | Project | `sprint_id*` `project_id` | Start a planned sprint and lock baseline scope for burndown tracking. |
| `/sprint view` | Project | `sprint_id*` | View active sprint dashboard, committed story points, and progress. |
| `/sprint backlog` | Project | `project_id*` | View project backlog tasks not yet assigned to a sprint. |
| `/sprint assign` | Project | `task_id*` `sprint_id*` `project_id` | Move or assign a project task into a specific sprint. |
| `/sprint set-points` | Project | `task_id*` `points*` | Assign Fibonacci Story Points (`1, 2, 3, 5, 8, 13, 21`) to a task. |
| `/sprint burndown` | Project | `sprint_id*` | Render Sprint Burndown Chart comparing remaining points against the ideal line. |
| `/sprint cfd` | Project | `sprint_id*` | Generate Cumulative Flow Diagram (CFD) to detect workflow bottlenecks. |
| `/sprint velocity` | Project | `project_id*` | Analyze historical Team Velocity across sprints and forecast backlog completion. |
| `/sprint retro` | Project | `sprint_id*` `project_id` | Open interactive Sprint Retrospective board with Dot Voting. |
| `/sprint close` | Project | `sprint_id*` `project_id` | Close an active sprint, record velocity, and roll incomplete tasks cleanly to backlog. |
| `/epic create` | Project | `project_id*` `name*` `description` `color` | Create a high-level Epic grouping related tasks inside a project. |
| `/epic list` | Project | `project_id*` | List all Epics inside a project with completion percentages. |
| `/epic attach` | Project | `task_id*` `epic_id*` `project_id` | Attach a project task to a parent Epic. |
| `/epic view` | Project | `epic_id*` | Render the hierarchical Epic Tree and progress roll-up. |
| `/roadmap create` | Project | `project_id*` | Create a new Strategic Milestone on a project roadmap. |
| `/roadmap attach` | Project | `task_id*` `milestone_id*` `project_id` | Link a task to a Strategic Milestone for automated health tracking. |
| `/roadmap view` | Project | `project_id*` | View Strategic Roadmap progress and automated RAG health predictor. |
| `/roadmap graph` | Project | `project_id*` | Render a Topological DAG & Critical Path PNG highlighting Critical Path nodes and high Betweenness Centrality hubs. |
| `/poker start` | Server | `task_id*` | Launch a real-time Planning Poker card session so teammates estimate Story Points without bias. |
| `/standup config` | Server | `channel*` `time` | Configure team channel and daily check-in reminder time for async standups. |
| `/standup submit` | Server | — | Open the Daily Standup modal (Yesterday / Today / Blockers). |
| `/standup digest` | Server | — | Compile and post today's team standup responses into the standup channel. |

</details>

---

### 5. Focus, Time & Day Planner (34)

<details>
<summary><strong>View all 34 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/focus start` | Personal | `task_id` | Start a Pomodoro deep-work session optionally linked to a specific task. |
| `/focus status` | Personal | — | Check remaining time on your active Pomodoro session. |
| `/focus stop` | Personal | — | Stop your active Pomodoro session early. |
| `/focus chime toggle` | Personal | — | Enable or disable personal audio/bell chimes during Voice Focus cycles. |
| `/focus ambient` | Server | `mode` `volume` | Stream pure-math 48kHz PCM ambient soundscapes (Brown, Pink, Binaural 40Hz/10Hz, Rain) in Voice with zero FFmpeg. |
| `/focus lobby` | Server | `action` `topic` `work_minutes` `break_minutes` | Create or manage a synchronized Co-Working Pomodoro Lobby (Body Doubling +25% Co-op EXP bonus). |
| `/focus profile` | Personal | `preset` `work_minutes` `break_minutes` `daily_goal_minutes` | Set your adaptive Pomodoro rhythm (Classic 25/5, Deep Work 50/10, Ultradian 90/20, Micro-Sprint 15/3, or Custom) & daily streak goal. |
| `/focus guard` | Personal | `action` `grace_seconds` | Toggle Voice AFK Guard, log distractions, and inspect your 7-day Shannon Entropy Fragmentation Index. |
| `/focus milestones` | Personal | — | View your lifetime Deep-Work hours, continuous Focus Streak, and unlocked Hour Badges (10h, 50h, 100h, 500h). |
| `/focus voice bind` | Server | `channel*` `work_minutes` `break_minutes` | Turn a Discord Voice Channel into a synchronized Virtual Focus Room (work/break intervals). |
| `/focus voice status` | Server | `channel*` | Check the current work/break cycle status of a Virtual Focus Room. |
| `/focus voice unbind` | Server | `channel*` | Unbind a Voice Channel from the Virtual Focus Room system. |
| `/time timer start` | Personal | `task_id*` `note` | Start a live stopwatch timer to accurately track time spent on a task. |
| `/time timer status` | Personal | — | Check elapsed duration of your currently running stopwatch timer. |
| `/time timer stop` | Personal | — | Stop the live stopwatch and automatically save the logged time entry. |
| `/time log` | Personal | `task_id*` `hours*` `note` `is_billable` | Manually log worked hours on a task (supports billable flag for project budgets). |
| `/time timesheet` | Personal | `member` `period` | View and export detailed timesheet reports by member and period. |
| `/time estimation` | Personal | `project_id` `member` | Compare estimated vs actual hours to measure estimation variance. |
| `/dayplan` | Personal | `start_time` `end_time` `focus_mins` `break_mins` | Generate a conflict-free time-blocked daily schedule from your prioritized pending tasks. |
| `/calendar link` | Personal | — | Create a private ICS calendar subscription URL for Google Calendar / Apple Calendar / Outlook. |
| `/calendar rotate` | Personal | — | Regenerate your calendar token if a previous subscription link was leaked. |
| `/calendar revoke` | Personal | — | Disable and revoke your active calendar subscription link. |
| `/portal board` | Personal | `project_id` `view` | Generate a 15-minute HMAC-signed link to open a self-contained web Kanban & Gantt board. |
| `/portal status` | Project | `project_id` `action` | Create, rotate, or revoke an opt-in read-only SLA & Project Health status page URL. |
| `/portal graph` | Project | `project_id` | Open a signed interactive SVG Mindmap & Dependency Explorer with PageRank, Betweenness & Louvain clusters. |
| `/portal rss` | Personal | `project_id` `feed_format` `action` | Create, rotate, or revoke an authenticated Atom 1.0 / RSS 2.0 deadline & activity feed URL. |
| `/portal invoice` | Project | `project_id` `days` `billable_only` | Generate a signed printable Client Timesheet & Invoice web view ready for Save as PDF. |
| `/portal badge` | Project | `project_id` `metric` `action` | Create, rotate, or revoke live Pure-Python SVG status badges (sprint, sla, tasks, health) for wikis & docs. |
| `/study deck-create` | Personal | `name*` `description` `project_id` | Create a personal Spaced Repetition flashcard deck powered by SM-2+ & Ebbinghaus. |
| `/study deck-list` | Personal | — | List your flashcard decks with due-card counts and total cards. |
| `/study add-card` | Personal | `deck_id*` | Open a modal to add a Front/Back flashcard into one of your study decks. |
| `/study import-doc` | Server | `document*` `deck_name` | Extract flashcards automatically from Markdown # / ## / ### headings of a /doc wiki page. |
| `/study review` | Personal | `deck_id*` | Start an interactive SM-2+ spaced repetition review session (Reveal + Again/Hard/Good/Easy). |
| `/study stats` | Personal | `deck_id` | Inspect Ebbinghaus Retrievability R(t), SM-2+ Stability, Ease Factor, and retention rate. |

</details>

---

### 6. Search & Productivity Analytics (31)

<details>
<summary><strong>View all 31 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/search` | Personal | `query` `mode` `status` `priority` `sort` `scope` `page_size` | Search tasks with PostgreSQL FTS, Local BM25+ Character N-Gram semantic retrieval, or Hybrid RRF fusion. |
| `/recommend tasks` | Personal | `limit` `scope` `preset` | Rank what to work on next using Adaptive MWU + Thompson Sampling/UCB1 Bandit + WSJF or rule presets. |
| `/recommend rebalance` | Personal | `reset` | Inspect or reset your personalized MWU WeightConfig, Thompson Sampling/UCB1 Bandit arms, and WSJF blend. |
| `/task-stats` | Personal | — | Interactive personal Productivity Dashboard (Score, Velocity, Timeliness, Category breakdown). |
| `/stats overview` | Personal | — | Quick summary card of your completed, pending, and overdue task counts. |
| `/stats estimation` | Personal | `project_id` `member` | Inspect time-estimation accuracy and variance across your tasks or a project. |
| `/stats radar` | Personal | `member` | Render a 6-Axis Productivity Radar Chart PNG comparing this month vs last month. |
| `/analytics snapshot` | Personal | — | Generate and send your local 4-panel weekly productivity snapshot PNG straight to DM. |
| `/analytics weekly` | Personal | `enabled*` `day` | Enable or disable automated Sunday/Monday morning weekly DM productivity digests. |
| `/analytics sparkline` | Personal | — | Plot your 7-day productivity trend using crisp Unicode Sparklines and Braille Waves. |
| `/analytics peak-hours` | Personal | `days` | Render a 24-hour Polar Rose productivity clock and discover Golden Focus Windows via Cosinor regression. |
| `/analytics flow` | Personal | `days` `project_id` | Plot Lead Time & Cycle Time Control Chart with Streaming P² percentiles (P50/P85/P95) and MAD outlier detection. |
| `/analytics wrapped` | Personal | `period` | Generate a high-resolution Quarterly or Yearly 'Productivity Wrapped' poster PNG with Pillow. |
| `/forecast simulate` | Personal | `project_id` `sprint_id` `milestone_id` `trials` | Run 10,000-trial Monte Carlo Sprint/Milestone forecast (P50/P80/P95) with PERT Beta, Markov Chain & Brier Score PNG. |
| `/forecast what-if` | Personal | `task_id*` `delay_days*` | Simulate upstream task delay across the project dependency DAG without modifying the database. |
| `/forecast drift` | Personal | `project_id` `weeks` | Detect Velocity Drift & Scope Creep via EWMA, Holt-Winters, Kalman Filter, Page CUSUM & KL/JS Divergence. |
| `/forecast suggest-due` | Personal | `estimated_hours*` `priority` `horizon_days` | Propose 3 safest due dates using Bayesian Bias Calibration, Poisson Interrupt Buffer & ergonomic break buffers. |
| `/retrospective` | Personal | — | View your weekly personal retrospective digest (wins, blockers, carryover). |
| `/portal flow` | Personal | `workflow_id*` | Open a 15-minute HMAC-signed Interactive HTML5 + SVG NativeFlow DAG Studio canvas in your browser (0% CDN). |
| `/optimize score` | Personal | `project_id` | Rank active tasks by Exponential-Decay WSJF using Bayesian-calibrated hours & blocker weights (F99/F103). |
| `/optimize schedule` | Personal | `hours` `project_id` | Compute provably optimal daily schedules with 0-1 Knapsack DP (15m grid) & Moore-Hodgson minimal-tardy O(n log n) (F100). |
| `/optimize weekplan` | Personal | `days` `hours_per_day` `project_id` | Optimize multi-day schedules via Simulated Annealing & 2-Opt minimizing tardiness, context switches & burnout (F125). |
| `/optimize wip` | Personal | `project_id` `target_cycle_days` | Calculate optimal Kanban WIP limits & queueing wait probability using Little's Law & Erlang-C (F102). |
| `/optimize entropy` | Personal | `days` | Measure context-switching fragmentation across projects & categories using Normalized Shannon Entropy (F106). |
| `/optimize balance` | Project | `project_id*` | Audit team workload fairness with Jain's Fairness Index & Gini Coefficient to prevent burnout bottlenecks (F107). |
| `/optimize assign` | Project | `project_id*` | Solve exact minimum-cost task-to-member assignment via the Hungarian (Kuhn-Munkres O(n³)) algorithm (F108). |
| `/optimize centrality` | Project | `project_id*` `graph_type` | Pinpoint Super-Blocker tasks or Keystone Wiki docs using PageRank, Brandes Betweenness & Louvain Modularity (F109/F128). |
| `/optimize markov` | Personal | `project_id` | Predict task lifecycle steps and Completed vs Cancelled probabilities via Absorbing Markov Chains N=(I-Q)⁻¹ (F119). |
| `/optimize pareto` | Personal | `project_id` | Extract the 4D Golden Pareto Frontier (NSGA-II Layer 0) across Impact, -Effort, BlockerRelief & Urgency (F131). |
| `/optimize risk` | Personal | `project_id` | Audit 48h Zombie/SLA risk via Kaplan-Meier Survival & Weibull Hazard, PERT Critical Path (erf) & Wiki Decay (F101/F115/F122). |
| `/optimize calibrate` | Personal | — | Run Brier Score self-auditor, KL/JS/KS/Wasserstein drift check, Consistent Hash Ring & 38-engine catalog status (F130/F132). |

</details>

---

### 7. Automations, Routines & SLA (15)

<details>
<summary><strong>View all 15 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/automation create` | Server | `name*` `trigger_event*` `condition_json` `action_json` | Create a no-code Event-Condition-Action (ECA) workflow automation rule in this server. |
| `/automation list` | Server | — | List all configured ECA automation rules in this server. |
| `/automation toggle` | Server | `rule_id*` | Enable or disable an ECA automation rule by ID without deleting it. |
| `/automation cron` | Server | `name*` `cron_expr*` `action_json*` `timezone` | Schedule a native 5-field Cron automation rule (e.g. '0 9 * * 1-5') with single or multi-step chained actions. |
| `/automation history` | Server | `rule_id` | Inspect recent ECA & Cron execution history logs (Success / Skipped / Error & latency). |
| `/automation delete` | Server | `rule_id*` | Delete an ECA automation rule permanently. |
| `/automation escalation set` | Project | `project_id*` `lead_mention*` | Configure automatic escalation lead notifications when critical tasks stall. |
| `/automation escalation status` | Server | — | Check currently escalated critical tasks across this server. |
| `/routine rule-add` | Server | `event*` `template*` `role` | Auto-assign a template workflow when a member joins the server or receives a Discord role. |
| `/routine rule-list` | Server | — | List all active event-driven routine rules in this server. |
| `/routine rule-remove` | Server | `rule_id*` | Remove a routine rule by ID. |
| `/sla config` | Project | `project_id*` `p7_hours` `p6_hours` `p5_hours` `p4_hours` | Set SLA resolution/response hour thresholds per priority (P7 down to P4) on a project. |
| `/sla status` | Project | `project_id*` | View project SLA compliance rate and at-risk countdown dashboard. |
| `/sla breaches` | Server | `project_id` | List all active or recent SLA-breached tasks needing escalation. |
| `/sla holidays` | Server | `action*` `holiday_date` `holiday_name` `start_hour` `end_hour` `work_days` `timezone` | Configure guild business hours and holidays so SLA clocks pause off-hours and recurrences shift past holidays. |

</details>

---

### 8. RPG, Quests, Kudos & Streaks (40)

<details>
<summary><strong>View all 40 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/level` | Personal | `member` | View your or a teammate's Productivity RPG Level, Title, and XP progress bar. |
| `/rpg status` | Personal | `member` | Inspect detailed RPG stats, EXP multipliers, class tier, and rank. |
| `/rpg leaderboard` | Server | — | Rank server members by Productivity RPG Level and total EXP. |
| `/rpg talents` | Personal | — | Allocate RPG Talent Points across 4 branches (Sprinter, Deep Monk, Guild Paladin, Knowledge Sage). |
| `/rpg card` | Personal | `member` | Render a shareable Pillow RPG Character & 6-Axis Radar Stats Card PNG (Coins, Talents, Badges). |
| `/rpg trophy-role` | Admin | `action` `trigger_type` `trigger_value` `role` `mapping_id` | Map RPG Levels or Achievement Badges to auto-synced Discord Roles (Admin) or sync your roles now. |
| `/quest view` | Server | — | View active Server Co-op Raid Quest boss HP and collective contribution progress. |
| `/quest list` | Server | — | Browse current and completed Guild Co-op Quests in this server. |
| `/quest boss` | Server | `action` `name` `archetype` `hp` `weakness_tags` | View, spawn (Admin), or strike the Weekly Guild Boss Raid (HP Phases 1-3, 2x Crits, Shapley Payout & Battle Card PNG). |
| `/shop browse` | Personal | — | Browse the Focus Coins Reward Store (anti-inflation balanced) and check your Focus Coins balance. |
| `/shop buy` | Personal | `item_id*` `custom_title` | Redeem Focus Coins for Streak Freeze Tokens, Custom RPG Titles, or server reward tickets. |
| `/shop add-item` | Admin | `name*` `price*` `description` `stock` | Add a custom reward item to this server's Focus Coins shop (Admin). |
| `/shop inventory` | Personal | — | View your purchased reward tickets and Focus Coins balance. |
| `/bounty` | Personal | — | View & claim your procedural Daily (3) and Weekly (1) Productivity Bounties for bonus EXP + Focus Coins. |
| `/league standings` | Server | — | View 4-week Seasonal Guild League divisions (Bronze to Mythic) ranked fairly via Wilson Score (F113). |
| `/league advance` | Admin | — | Execute Promotion/Demotion and Soft-Reset into the next 4-week Guild League Season (Admin). |
| `/duel challenge` | Server | `opponent*` `duration` | Challenge another server member to an opt-in 24h or 72h Productivity Duel (Glicko-2 Rating). |
| `/duel view` | Personal | — | Inspect your active Productivity Duels with live Weighted Score comparison. |
| `/duel leaderboard` | Personal | — | View top Productivity Duel players ranked by Glicko-2 Rating (F114). |
| `/quest create` | Server | `title*` `target_tasks*` `days` `min_tasks` `exp_reward` `badge_reward` `description` | Launch a new Server Co-op Quest with target tasks, duration, EXP & badge rewards. |
| `/kudos send` | Server | `to*` `reason*` `task_id` | Send appreciation Kudos points and a thank-you note to a helpful teammate. |
| `/kudos history` | Server | `member` | View recent Kudos messages received by you or a member. |
| `/kudos leaderboard` | Server | `period` | View the server's top teammates by Kudos gratitude score. |
| `/streak` | Personal | `heatmap` | View your task-completion streak and optional 365-day contribution heatmap. |
| `/habits` | Personal | — | Inspect unlocked productivity badges, milestones, and recurring habit consistency. |
| `/goal create` | Personal | `title*` `scope` `cycle` `project_id` `days` | Create a Multi-Tier OKR Objective (Personal, Project, or Guild) for a Monthly, Quarterly, or Yearly cycle. |
| `/goal kr` | Personal | `objective_id*` `title*` `kr_type` `target` `unit` `weight` | Add a Key Result (Numeric, Percentage, Binary Milestone, or Time Budget) to an Objective. |
| `/goal update` | Personal | `kr_id*` `value*` | Record a progress check-in value for a Key Result (feeds OLS Trajectory forecasting). |
| `/goal link` | Personal | `kr_id*` `source*` `project_id` `tag` | Auto-link a Key Result to live PostgreSQL telemetry (project_tasks, tag_tasks, focus_hours, or peer_kudos). |
| `/goal view` | Personal | `objective_id` `project_id` | View OKR progress dashboards with OLS Trajectory Forecasting (F112) and Spearman Habit Impact (F129). |
| `/habit create` | Personal | `name*` `habit_type` `frequency` `weekdays` `weekly_quota` `rest_days` `grace_tokens` `emoji` | Create a dedicated Positive or Quit Micro-Habit (Daily, Specific Weekdays, or Weekly Quota) with Rest Days & Grace Tokens. |
| `/habit check` | Personal | `habit_id` `relapsed` | Check in a habit or open the interactive Habit Stacking check-in board. |
| `/habit stack` | Personal | `habit_id*` `next_habit_id` | Chain two habits together (Habit A -> Habit B) with automatic cycle detection. |
| `/habit skip` | Personal | `habit_id*` `note` | Spend a monthly Grace Skip Token on a habit today without breaking your active Habit Streak. |
| `/habit calendar` | Personal | `month` `year` | Render a Monthly Habit Calendar Matrix Heatmap Card PNG (Done, Stacked, Grace Skip, Rest, Missed). |
| `/habit list` | Personal | — | List all active Micro-Habits, streaks, stacking links, and remaining Grace Tokens. |
| `/leaderboard` | Server | `period` | View this server's shared-task completion leaderboard by period. |
| `/vacation start` | Personal | `days*` `reason` | Activate Vacation Mode to safely freeze your streak while taking time off. |
| `/vacation status` | Personal | — | Check remaining Vacation Mode days and Streak Freeze tokens. |
| `/vacation stop` | Personal | — | End Vacation Mode early and resume normal streak tracking. |

</details>

---

### 9. Wiki Docs, History & Backup (27)

<details>
<summary><strong>View all 27 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/doc create` | Server | `doc_type*` `project_id` `task_id` `title` `file` | Create a multi-page Markdown Wiki Doc attached to a server, project, or task (modal or .md file). |
| `/doc view` | Server | `document*` | Read a Markdown Wiki document cleanly with paginated preview. |
| `/doc edit` | Server | `document*` `file` | Update an existing Markdown Wiki document via editor modal or uploaded `.md` file. |
| `/doc list` | Server | `project_id` `task_id` `doc_type` `query` | Browse or Full-Text Search (tsvector) across all Markdown Wiki docs. |
| `/doc delete` | Server | `document*` | Delete a Markdown Wiki document. |
| `/doc ask` | Server | `question*` `project_id` | Ask a question across Markdown wiki docs and retrieve Top-3 BM25+ ranked passages with highlighted terms & slugs. |
| `/doc graph` | Server | `project_id` | Render a Wiki [[slug]] & [[#task]] Knowledge Graph PNG ranked by PageRank and clustered via Louvain Modularity. |
| `/doc history` | Server | `document*` `revision_id` | Browse Markdown wiki document revision snapshots with unified diffs and one-click Rollback. |
| `/decision create` | Server | `project_id` | Author a numbered Architecture Decision Record (ADR) with Context, Options, Decision, and Consequences. |
| `/decision view` | Server | `adr*` | View an Architecture Decision Record by number (e.g. ADR-001 or 1) with status controls and .md export. |
| `/decision list` | Server | `project_id` `status` | List Architecture Decision Records filtered by project or lifecycle status. |
| `/decision status` | Server | `adr*` `status*` `superseded_by` | Transition an ADR status (Proposed, Accepted, Rejected, Deprecated, or Superseded). |
| `/decision postmortem` | Server | `task_id*` | Auto-generate a chronological Incident Postmortem report from a task's Audit Logs, Comments, and Reviews. |
| `/changelog generate` | Project | `project_id*` `sprint_id` `start_date` `end_date` `version` `export_file` | Auto-group finished tasks (`feat:`, `fix:`, `docs:`, `perf:`) into Release Notes or `CHANGELOG.md`. |
| `/changelog set-channel` | Project | `project_id*` `channel*` | Set the `#releases` announcement channel where project changelogs are published. |
| `/attach` | Personal | `task_id*` `file*` | Upload an image or document file attachment to a task. |
| `/attachments` | Personal | `task_id*` | List, open, download, or delete file attachments on a task. |
| `/history log` | Personal | `task_id*` | Inspect complete chronological audit log of edits and status changes on a task. |
| `/history diff` | Personal | `task_id*` `revision_id` | Compare task description snapshots as a Git Diff (`+`/`-`) with 1-click Rollback. |
| `/history archive` | Personal | `query` `tag` | Search tasks archived >90 days ago (including archived_metadata & custom_fields) and unarchive in 1 click. |
| `/export` | Personal | `format` `scope` | Export tasks as interactive HTML, CSV spreadsheet, Markdown Checklist (`.md`), or Complete Archive Bundle (`.zip`). |
| `/import` | Personal | `file*` `missing_deadline*` `format` | Bulk import tasks safely from CSV, JSON, iCalendar (`.ics`), or Markdown Checklist (`.md` with nested subtasks). |
| `/blueprint export` | Project | `project_id*` | Export a project's sanitized architecture (Milestones, Custom Fields, Perms, DoD, SLA, Rules) as `.blueprint.json`. |
| `/blueprint inspect` | Server | `file*` | Dry-run preview of a `.blueprint.json` file before deploying it into a server. |
| `/blueprint deploy` | Admin | `file*` `project_name` | Create a new project from a `.blueprint.json` file with Milestones, Fields, Perms, DoD Templates, SLA, and Rules. |
| `/trash` | Personal | — | Open the Recycle Bin to inspect deleted tasks before permanent purge and restore with 1 click. |
| `/restore` | Personal | `task_id*` | Restore a deleted task directly out of the Recycle Bin by Task ID. |

</details>

---

### 10. Settings, Themes & Admin (24)

<details>
<summary><strong>View all 24 commands</strong></summary>

| Command | Scope | Parameters | Description |
|---|:---:|---|---|
| `/setup` | Personal | `timezone` | Set your timezone (e.g. `Asia/Bangkok`) so deadlines and DM reminders fire accurately. |
| `/lang` | Personal | — | Switch bot UI language across 9 supported languages (TH, EN, ZH, JA, KO, ES, RU, FR, DE). |
| `/help` | Personal | `query` `category` `ephemeral` | Open this interactive Help Center, or jump straight to a command/category with autocomplete. |
| `/settings display` | Personal | `mode` | Toggle task & help density between `standard` (detailed) and `compact` (mobile-friendly). |
| `/settings theme` | Personal | `theme` | Quick-apply a preset or saved custom embed theme color. |
| `/theme list` | Personal | — | View active palette, built-in themes, and your saved custom Hex palettes. |
| `/theme select` | Personal | `theme` | Select a preset theme or one of your saved custom palettes. |
| `/theme create` | Personal | — | Design a custom Hex color palette and progress-bar style via modal. |
| `/theme delete` | Personal | `name` | Delete one of your saved custom color palettes. |
| `/privacy delete-my-data` | Personal | — | Permanently erase your personal data & anonymize shared history to `[Deleted User]` (GDPR). |
| `/theme guild` | Admin | — | Configure server-wide default Hex theme palette for shared embeds (Admin). |
| `/monitoring setup` | Admin | — | Configure real-time error alerts & monitoring channel for this server via modal (Admin). |
| `/monitoring status` | Admin | — | View current monitoring & logging configuration for this server (Admin). |
| `/monitoring profiler` | Admin | — | Live Query Profiler dashboard: Streaming P² P50/P95/P99 latency, Count-Min Sketch heavy-hitters, per-table QueryCache telemetry & AIMD backpressure. |
| `/health` | Admin | — | Inspect real-time DB latency, memory usage, uptime, and system health (Admin). |
| `/errors` | Admin | — | View aggregated bot errors recorded during the last 24 hours (Admin). |
| `/cmdstats` | Admin | — | Inspect command invocation statistics and execution counts since bot start (Admin). |
| `/admin stats` | Owner | — | Bot-wide global metrics across all guilds, users, and tasks (Owner only). |
| `/admin cache_purge` | Owner | — | Purge expired in-memory user & query cache entries immediately (Owner only). |
| `/admin janitor` | Owner | `action` `archive_days` `trash_days` `audit_days` | Run smart archival & cleanup: archive done tasks >90d, purge trash >30d, compact audits >180d (Owner). |
| `/admin audit-verify` | Admin | `limit` | Verify the tamper-evident SHA-256 hash chain across `audit_log` to detect edits or deletions. |
| `/admin restore-bundle` | Admin | `file*` `mode` | Dry-run preview or idempotently restore tasks, checklists, categories, and wiki docs from a `/export format:backup` `.zip`. |
| `/admin modules` | Admin | `module` `enabled` | Enable or disable optional bot modules per server (RPG, Agile, Wiki, Study, Focus, Goals, Analytics, Automation). |
| `/settings dnd` | Personal | `enabled` `start` `end` | Configure timezone-aware Quiet Hours / Do Not Disturb so DMs bundle into one Quiet Summary afterward. |

</details>

---

## 🎛️ Interactive UI, Pillow Studio & Pure-Python Audio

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

### Pure-Python Pillow Visualization Studio (11 Renderers · Zero External Chart APIs)
All charts, cards, and graphs are rendered in-process with `Pillow` (offloaded via `asyncio.to_thread` with deterministic `with Image.new(...)` cleanup and `@lru_cache` fonts):
- **Analytics & Wrapped ([analytics/renderer.py](analytics/renderer.py))**: 4-panel Weekly Productivity Snapshot, 24-Hour Polar Rose Peak-Hours Clock, Cycle/Lead Time Scatter Control Chart, and Quarterly/Yearly Productivity Wrapped Poster.
- **Forecasting ([forecasting/renderer.py](forecasting/renderer.py))**: Monte Carlo 10,000-run Completion Histogram with P50/P80/P95 markers.
- **Visualization Studio ([visualization/](visualization/))**: 365-Day Contribution Heatmap, Sprint Burndown/CFD/Velocity Charts, Eisenhower 2×2 WSJF/Pareto Matrix Poster, Kanban Swimlane Snapshot, 6-Axis Productivity Radar Chart, Topological DAG & Critical Path Visualizer, Team Capacity vs Load Chart, and Unicode Sparklines.
- **Gamification, Habits, Knowledge & NativeFlow**: Boss Battle Card ([quests/boss_renderer.py](quests/boss_renderer.py)), RPG Character Card ([gamification/card_renderer.py](gamification/card_renderer.py)), 30-Day Habit Calendar Matrix ([goals_habits/renderer.py](goals_habits/renderer.py)), Wiki Knowledge Graph ([knowledge_base/graph_renderer.py](knowledge_base/graph_renderer.py)), Gantt PNG ([cpm_roadmap/gantt_renderer.py](cpm_roadmap/gantt_renderer.py)), and NativeFlow DAG & Execution Trace PNG ([native_flow/renderer.py](native_flow/renderer.py)).

### Zero-FFmpeg 48kHz Stereo PCM Audio Engine ([focus/audio_synth.py](focus/audio_synth.py))
- Synthesizes **48kHz stereo PCM** harmonic chimes and continuous ring-buffered ambient soundscapes directly in pure Python math—no MP3 files and no FFmpeg required:
  - **Brownian & Pink Noise** (Voss–McCartney algorithm)
  - **Binaural Beats** (40Hz Gamma Focus / 10Hz Alpha Relax)
  - **Stochastic Raindrops** (random sine bursts over low-pass filtered noise)

### Defensive Architecture Principles
1. **User Identity & Guild Isolation**: Every button, modal, select, and federated action verifies caller identity, role permissions (`viewer` read-only guards), and home-guild boundaries.
2. **Persistent View Hydration**: `register_all_persistent_views()` binds active task views at startup so interactive buttons survive restarts.
3. **Optimistic Locking & Atomic Transitions**: Task completions, sprint starts, standup claims, boss damage, shop purchases, and checklist EXP awards use atomic SQL `RETURNING` / `FOR UPDATE` guards.
4. **DoD, Peer Review, Dedup & Burnout Guards**: `/done` checks DoD checklists and `In_Review` peer-review gates; `/add` warns on MinHash+LSH duplicates (`>= 80%`) with 1-click Merge; `/workload` flags capacity contention; `all_signoff` tasks require every assignee to sign off.

---

## ⚡ Performance, Caching & 24/7 Stability

### 1. True LRU Caching Engine ([core/database.py](core/database.py))
All in-memory caches use thread-safe `collections.OrderedDict.move_to_end()` $O(1)$ **True LRU** eviction:
- **`UserCache`**: `max_size=5,000`, TTL `300s` (caches user profile, timezone, language, theme, DND & display mode).
- **`StatsCache`**: `max_size=5,000`, TTL `60s` (caches combined single-CTE productivity analytics).
- **`QueryCache` (L1 Read Cache)**: `max_size=2,048`, TTL `DB_QUERY_CACHE_TTL` (default `30.0s`), with **table-scoped invalidation across all 117 `_KNOWN_TABLES`**, heartbeat-write bypass, and automatic bypass/invalidation for mutating `RETURNING`/CTE SQL.
- **Bounded Auxiliary Caches**: Guild feature flags, NativeFlow compiled DAGs, BM25+ tokenizers, and `@lru_cache` Pillow font handles all use bounded caches to guarantee flat memory footprint during 24/7 operation.

### 2. Connection Pool, Audit Lock, Batching & Non-Blocking Offloading
- **`asyncpg` Pool**: `min_size=1`, `max_size=2..20` (`DB_POOL_SIZE=5`), `statement_cache_size=0` (Supabase/PgBouncer safe), `ssl="require"`, UTC session timezone, exponential backoff with jitter retries.
- **Zero-Starvation Audit Chaining**: `db.alog_action()` serializes SHA-256 hash-chain updates via an in-process `asyncio.Lock` (`_audit_lock`) paired with PostgreSQL `pg_advisory_xact_lock`, preventing pool starvation under concurrent bursts.
- **Batch SQL Operations**: High-volume writes and renewals use PostgreSQL `UNNEST`, `executemany`, and `FOR UPDATE SKIP LOCKED` to avoid $N+1$ round-trips.
- **CPU-Bound Thread Offloading (`asyncio.to_thread`)**: All 11 Pillow renderers, Graph Centrality/Louvain algorithms, 10,000-run Monte Carlo simulations, BM25+ indexing, ZIP backup/restore & SHA-256 verification, and Ranked-Choice/Schulze vote tallies run off the Discord gateway event loop.
- **Tracked Background Tasks & Retention**: Fire-and-forget coroutines are tracked in `_BG_TASKS` with error callbacks; non-blocking ambient voice cleanup prevents disconnects from stalling the loop; automated **30–90 day retention pruning** keeps execution logs, DLQ, alerts, and audit tables bounded.
- **Non-Blocking Logging ([monitoring/logger_setup.py](monitoring/logger_setup.py))**: `QueueHandler(maxsize=10,000)` + `QueueListener` writing to rotating `logs/bot.log` (5MB×5), `logs/errors.log` (2MB×10), and `logs/commands.log` (10MB×7).

### 3. Targeted Partial, Composite, GIN & Trigram Indexes (`v27`–`v28`, `v45`–`v49`, `v64`)
- **Schema v64 Performance Index Overhaul** adds targeted partial, composite, and cascade indexes across Gen 6.0 tables (NativeFlow runs/DLQ/queue, OKRs/habits, gamification economy/duels, audit ledger, DND queue, forecasts, and task lookups).
- GIN indexes power `tasks.search_vector`, `project_documents` FTS, `tasks.custom_fields` JSONB, and `pg_trgm` trigram similarity.

---

## 🔄 Background Automation, Schedulers (22 Loops) & Listeners

### 22 Active `@tasks.loop` Schedulers

| Loop | Cog Module | Default Cadence | Primary Responsibility & Guards |
|---|---|:---:|---|
| `reminder_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `30 min` (`REMINDER_INTERVAL_MIN`) | Channel/DM warnings for approaching & overdue tasks (`last_reminder` debounce) |
| `recurring_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `60 min` (`RECURRING_INTERVAL_MIN`) | Renews due recurring tasks under `FOR UPDATE SKIP LOCKED` with $O(1)$ fast-forward |
| `deadline_dm_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `15 min` (`DM_REMINDER_INTERVAL_MIN`) | Sends private DM alerts at 24h, 3h, and 1h thresholds (`dm_reminded` bitmask) |
| `daily_digest_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `1 min` | Dispatches user-configured Daily Digest in local timezone (`last_digest_date` guard) |
| `weekly_retrospective_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `1 min` | Dispatches Sunday 20:00 local Weekly Retrospective DM (atomic claim) |
| `cleanup_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `10 min` | Prunes expired in-memory cache entries and stale transient state |
| `janitor_loop` | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `24 hours` | Smart Janitor: archives done tasks >90d, purges trash >30d, prunes 30–90d operational logs |
| `dnd_flush_loop` *(Gen 6)* | [handlers/reminders_cog.py](handlers/reminders_cog.py) | `5 min` | Delivers batched Quiet Summary DMs once a user's Quiet Hours / DND window ends |
| `weekly_digest_loop` *(Gen 6)* | [analytics/cog.py](analytics/cog.py) | `1 min` | Sends automated local Pillow Weekly Productivity Snapshot PNG + Sparkline per user timezone |
| `session_loop` | [focus/cog.py](focus/cog.py) | `15 sec` | Advances durable Pomodoro work/break cycles (supports Flow-State `+15m` extend) |
| `lobby_loop` *(Gen 6)* | [focus/cog.py](focus/cog.py) | `15 sec` | Advances synchronized Co-Working Pomodoro Lobbies and awards +25% Co-Op EXP |
| `voice_room_loop` | [focus/cog.py](focus/cog.py) | `20 sec` | Advances Virtual Voice Focus Rooms, ambient PCM playback & AFK guard tracking |
| `streak_reminder_loop` | [gamification/cog.py](gamification/cog.py) | `1 min` | Evening 20:00 local streak-preservation reminders (respects Vacation Mode) |
| `duel_settlement_loop` *(Gen 6)* | [gamification/cog.py](gamification/cog.py) | `2 min` | Settles expired Productivity Duels and updates Elo / Glicko-2 ratings |
| `escalation_and_sla_loop` | [automation/cog.py](automation/cog.py) | `5 min` | Fires L1/L2 escalations and business-hours-aware 75% warning / 100% SLA breach alerts |
| `cron_scheduler_loop` *(Gen 6)* | [automation/cog.py](automation/cog.py) | `1 min` | Evaluates Pure-Python 5-Field Cron automation rules and chains multi-step actions |
| `standup_schedule_loop` | [standup/cog.py](standup/cog.py) | `1 min` | Dispatches scheduled Daily Standup prompt embeds (`last_sent_date` atomic claim) |
| `cron_interval_loop` *(Gen 6)* | [native_flow/cog.py](native_flow/cog.py) | `60 sec` | Fires NativeFlow DAG workflows configured with Cron or Interval triggers |
| `suspended_resume_loop` *(Gen 6)* | [native_flow/cog.py](native_flow/cog.py) | `30 sec` | Resumes durable Wait/Delay nodes and times out unanswered Approval Gates |
| `priority_queue_loop` *(Gen 6)* | [native_flow/cog.py](native_flow/cog.py) | `15 sec` | Drains the 24/7 NativeFlow priority execution queue with AIMD/Token-Bucket pacing |
| `self_healing_watchdog_loop` *(Gen 6)* | [native_flow/cog.py](native_flow/cog.py) | `5 min` | Auto-recovers stalled workflows, triggers circuit breakers, and moves fatal runs to DLQ |
| `math_self_calibration_loop` *(Gen 6)* | [math_engine/cog.py](math_engine/cog.py) | `6 hours` | Runs Bayesian estimation calibration, Nelder–Mead tuning, and Kaplan–Meier survival alerts |

### Continuous Workers & Event Listeners
- **Background Workers (2)**: `BulkWriter` (`500ms` / 50-item chunks) and `DashboardTracker` (`1.5s` debounce on optional Supabase Realtime CDC updates).
- **Cog Event Listeners (12)**:
  - `discord_native/reaction_cog.py`: `on_raw_reaction_add`
  - `focus/cog.py`: `on_voice_state_update`
  - `routine_workflows/cog.py`: `on_member_update`, `on_member_join`
  - `native_flow/cog.py`: `on_message`, `on_raw_reaction_add`, `on_raw_reaction_remove`, `on_thread_create`, `on_voice_state_update`, `on_member_update`, `on_member_join`, `on_scheduled_event_update`

---

## 🛡️ Security, Audit Integrity, RBAC, GDPR & RLS

1. **Tamper-Evident SHA-256 Hash-Chained Audit Ledger ([monitoring/audit_ledger.py](monitoring/audit_ledger.py))**:
   - Every audit record computes `entry_hash = SHA256(prev_hash || task_id || actor_id || action || timestamp)` under `_audit_lock` + `pg_advisory_xact_lock`. Run `/admin audit-verify` to verify chain integrity at any time.
2. **NativeFlow Zero-Trust Sandbox & Pre-Flight Validator ([native_flow/sandbox.py](native_flow/sandbox.py), [validator.py](native_flow/validator.py))**:
   - Strict `ast.parse()` expression whitelist (forbids `eval`/`exec`/dunder traversal, caps AST nodes ≤ 200 and eval timeout ≤ 20ms), ReDoS & OOM guards, Kahn/Tarjan cycle detection, causal hop limit ≤ 4, and Zero-Trust `CapabilityManifest` permission checks before activating any workflow.
3. **Granular RBAC, Peer Review & Federated Home-Guild Isolation ([collaboration/service.py](collaboration/service.py))**:
   - 3 roles (`lead`, `member`, `viewer`) + 6 permissions + Role-Gated Peer Review (`In_Review` / Request Changes).
   - Cross-guild federation strictly enforces **home-guild admin boundaries** so partner-guild admins cannot escalate privileges on another server's project.
4. **Per-Guild Modular Feature Flags ([core/feature_flags.py](core/feature_flags.py))**:
   - Server admins can toggle feature modules per guild (`/admin modules`) to tailor workspaces (e.g., disabling RPG/Duels/Shop in corporate guilds or Agile/CPM in study groups).
5. **Input Validation, Rate Limiter & Export Hardening ([core/security.py](core/security.py))**:
   - Thread-safe LRU-bounded (`10,000` buckets) sliding-window rate limits (`command` 30/min, `task` 100/hr, `search` 10/min, `export` 5/day, `300s` block).
   - **SSRF Guard** on backup restores/attachments (HTTPS-only, blocks private/loopback/metadata IPs, `allow_redirects=False`), **CSV Formula Sanitization**, **HTML/SVG Escaping**, and **HMAC-SHA256 Signed Portal Tokens** (15-min expiry, constant-time `hmac.compare_digest`).
6. **GDPR Right to be Forgotten ([privacy/](privacy/service.py))**:
   - `/privacy delete-my-data` computes impact preview, then atomically erases personal records & attachments while anonymizing shared project history to `[Deleted User]`.
7. **Optional PostgreSQL Row Level Security ([security_rls/](security_rls/migration_runner.py))**:
   - **4 versioned SQL files**: 8 `SECURITY DEFINER` helpers, 8 RLS-enabled tables, and 28 policies. Validate DB roles in staging before applying:
     ```bash
     python -m security_rls.migration_runner --dry-run
     python -m security_rls.migration_runner --apply
     python -m security_rls.migration_runner --export
     python -m security_rls.migration_runner --rollback
     ```

---

## 🗄️ Database Schema History (Auto-Migrations `v1` ➔ `v64`)

All **64 schema migrations** run automatically and idempotently on bot startup via `core/database.py` (using `schema_version` tracking and **117 managed tables**):

| Version | Era | Summary of Tables, Columns & Indexes Added |
|:---:|:---:|---|
| **`v1` – `v10`** | Gen 1–2 | `users`, `tasks`, `categories`, `subtasks`, `task_tags`, `task_templates`, `audit_log`, `focus_sessions`, `recurring_tasks`, `task_dependencies`, `projects`, `project_members`, `project_activity_log`, `task_assignments`, `task_comments`, `task_attachments`, `search_vector` GIN |
| **`v11` – `v20`** | Gen 3.0 | `user_streaks`, `user_badges`, `user_vacation_mode`, `saved_filters`, `task_checklists`, `checklist_templates`, `routine_rules`, `calendar_feed_tokens`, `task_revisions`, `guild_monitoring_config`, `bot_errors`, `command_stats` |
| **`v21` – `v30`** | Gen 4.0 | `user_themes`, `guild_themes`, `tasks.is_private`, `tasks.deleted_at`, `pg_trgm` trigram search, `user_rpg_stats`, `guild_quests`, `quest_contributions`, `peer_kudos`, `user_display_mode`, partial performance indexes |
| **`v31` – `v40`** | Gen 5.0 | `epics`, `sprints`, `sprint_snapshots`, `project_milestones`, `project_task_dependencies`, `standup_configs`, `standup_entries`, `task_time_logs`, `user_workload_capacities`, `automation_rules`, `task_sla_configs`, `task_sla_tracking`, `project_escalation_configs`, `project_documents` (FTS), `project_custom_fields`, `project_changelog_configs`, `project_federation_links`, `task_signoffs` |
| **`v41` – `v48`** | Gen 5.0 | `tasks_archive`, `focus_voice_rooms`, `project_role_permissions`, `project_forum_links`, `project_scheduled_events`, index deduplication, `saved_filters` guild-scoping |
| **`v49`** | Stability | Repair `saved_filters` guild constraint & streak lookup index |
| **`v50`** | Gen 6 · P1 | Local Self-Contained Analytics & Flow Telemetry (`users.weekly_digest`, `task_completion_events`) |
| **`v51`** | Gen 6 · P2 | Monte Carlo Forecast Calibration (`forecast_calibration_log`, Brier score tracking) |
| **`v52`** | Gen 6 · P3 | Local NLP, BM25+, Naive Bayes & Adaptive Weights (`task_embeddings_tfidf`, `user_tag_cooccurrence`, `user_recommend_weights`, `recommend_feedback_log`) |
| **`v53`** | Gen 6 · P4 | Pure In-Process Micro-Portal Rotatable Tokens (`portal_status_tokens`, `portal_feed_tokens`, `portal_badge_tokens`, `projects.hourly_rate`) |
| **`v54`** | Gen 6 · P5 | Pure-Python PCM Soundscapes & Co-Working Focus (`focus_profiles`, `focus_lobbies`, `focus_lobby_members`, `focus_distraction_logs`, `focus_milestones`) |
| **`v55`** | Gen 6 · P6 | Multi-Tier Goals (OKRs) & Habit Tracker 2.0 (`goals`, `goal_key_results`, `user_habits`, `habit_logs`, `habit_chains`) |
| **`v56`** | Gen 6 · P7 | Gamification 3.0 (`guild_boss_raids`, `boss_damage_log`, `user_wallets`, `guild_shop_items`, `shop_purchases`, `user_talents`, `daily_bounties`, `guild_leagues`, `guild_trophy_roles`, `productivity_duels`, `user_duel_ratings`) |
| **`v57`** | Gen 6 · P9 | Engineering Governance, ADRs & Spaced Repetition (`doc_backlinks`, `doc_revisions`, `project_adrs`, `study_decks`, `study_cards`, `study_review_logs`, `task_comments.parent_comment_id`, `tasks.review_status`) |
| **`v58`** | Gen 6 · P10 | Hyper-Automation 2.0, Native Cron & Business Hours (`automation_rule_runs`, `guild_business_hours`, `guild_holidays`) |
| **`v59`** | Gen 6 · P11 | Cryptographic Audit Integrity & Modular Feature Flags (`audit_log.prev_hash`, `audit_log.entry_hash`, `guild_feature_flags`) |
| **`v60`** | Gen 6 · P12 | Command Macros, Consensus Polls & Quiet Hours DND (`command_macros`, `consensus_polls`, `consensus_votes`, `user_dnd_settings`, `dnd_notification_queue`) |
| **`v61`** | Gen 6 · P13 | NativeFlow DAG Workflow Automation Studio (`native_workflows`, `native_workflow_versions`, `native_workflow_runs`, `native_workflow_suspended`, `native_workflow_dlq`, `native_workflow_static_data`, `native_workflow_queue`, `native_workflow_signals`) |
| **`v62`** | Gen 6 · P14 | Applied Math Engine Self-Calibration & Survival Alerts (`math_calibration_params`, `math_survival_alerts`) |
| **`v63`** | Bugfix | Allow `'Blocked'` status in `tasks_status_check` constraint |
| **`v64`** | Perf / 24-7 | Partial, composite & cascade index overhaul across all Gen 6.0 tables |

---

## ☁️ Local Self-Contained Analytics & Optional Supabase Integrations

In **Gen 6.0**, all analytics, charts, forecasting, NLP search, and DAG automation run **100% locally in-process** using PostgreSQL + Python + Pillow. External cloud services are strictly optional:

1. **PostgreSQL (`asyncpg` — Required)**: Works with Supabase PostgreSQL, Neon, RDS, or self-hosted PostgreSQL 14+.
2. **Supabase Realtime CDC (Optional — `realtime/`)**: Set `SUPABASE_REALTIME_ENABLED=true` + `SUPABASE_URL`/`SUPABASE_KEY` to push live task updates directly to pinned Discord Project Dashboards (`1.5s` debounce).
3. **Supabase Storage (Optional — `storage/`)**: Set `SUPABASE_STORAGE_ENABLED=true` to store `/attach` task attachments (up to `MAX_ATTACHMENT_SIZE_MB`, default 15 MB) with signed download URLs.
4. **Legacy Deno Edge Function (`supabase/functions/` — Optional/Deprecated)**: No longer required by `/analytics`; kept only for backwards compatibility if manually deployed.

---

## 🌐 Embedded Async Webserver & HMAC-Signed Micro-Portal

When `WEBSERVER_ENABLED=true`, [utils/webserver.py](utils/webserver.py) and [portal/routes.py](portal/routes.py) run an embedded `aiohttp` server alongside the bot (default `0.0.0.0:8080`, zero external CDN/JS frameworks):

| Endpoint | Auth / Security | Description |
|---|:---:|---|
| `GET /` | Public | Lightweight service status banner |
| `GET /health` | Public | Liveness probe (bot ready state, DB pool ping, uptime) |
| `GET /ready` | Public | Readiness probe (`200 OK` when Discord gateway + DB pool are healthy) |
| `GET /metrics` | Optional Bearer (`METRICS_AUTH_TOKEN`) | Prometheus-compatible metrics (uptime, guild/task counts, cache hit rates, latency) |
| `GET /calendar/{token}.ics` | Per-User Secret Token | Live RFC 5545 iCalendar feed for Apple Calendar, Google Calendar, and Outlook |
| `GET /portal/board?token=...` | HMAC-SHA256 (15m TTL) | Self-contained HTML5/CSS3 Web Kanban & Gantt Board Viewer |
| `GET /portal/status/{token}` | Rotatable Opt-In Token | Read-only Guild/Project SLA & Health Status Page with auto-refresh |
| `GET /portal/graph?token=...` | HMAC-SHA256 (15m TTL) | Interactive Inline-SVG Dependency Mindmap (Pan/Zoom, PageRank & Louvain highlights) |
| `GET /portal/invoice?token=...` | HMAC-SHA256 (15m TTL) | Printable Billable Timesheet & Client Invoice (`@media print` Save-as-PDF ready) |
| `GET /portal/flow?token=...` | HMAC-SHA256 (15m TTL) | Interactive Inline-SVG NativeFlow DAG Canvas with live node status (Green/Yellow/Red) |
| `GET /feed/{token}.xml` | Rotatable Secret Token | Authenticated Atom 1.0 / RSS 2.0 Activity & Deadline Feed |
| `GET /badge/{token}/{metric}.svg` | Rotatable Secret Token | Live Pure-Python Dynamic SVG Status Badges (Sprint %, SLA %, Open Tasks) |

---

## 🚀 Installation & Setup Guide

### Prerequisites
- **Python 3.11+**
- **PostgreSQL 14+** (Supabase PostgreSQL recommended)
- **Discord Bot Token** with **Message Content** & **Server Members** privileged intents enabled in the Discord Developer Portal

### 1. Clone & Create Virtual Environment
```bash
git clone <your-repo-url>
cd "to do list bot gen 2"
python -m venv .venv

# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# Linux / macOS
source .venv/bin/activate
```

### 2. Install Dependencies
```bash
pip install -r requirements.txt
```

### 3. Configure Environment Variables
```bash
cp .env.example .env
# Edit .env and fill in DISCORD_TOKEN and SUPABASE_HOST / SUPABASE_USER / SUPABASE_PASSWORD / SUPABASE_DB
```

### 4. Launch the Bot
```bash
python main.py
```
On first boot, `core/database.py` automatically runs migrations `v1` ➔ `v64` (117 tables), registers all **39 extensions**, syncs the **313 commands**, hydrates persistent views, and starts the embedded `aiohttp` Micro-Portal.

---

## ⚙️ Environment Variables Reference

| Category | Variable | Default | Description |
|---|---|---|---|
| **Discord** | `DISCORD_TOKEN` | *(Required)* | Discord Bot Token |
| | `COMMAND_PREFIX` | `!` | Legacy prefix fallback |
| | `BOT_OWNER_IDS` | `""` | Comma-separated Discord User IDs for `/admin` owner commands |
| **PostgreSQL** | `SUPABASE_HOST` | *(Required)* | PostgreSQL / Supabase DB host |
| | `SUPABASE_PORT` | `5432` | PostgreSQL port (`6543` for PgBouncer transaction pooler) |
| | `SUPABASE_DB` | `postgres` | Database name |
| | `SUPABASE_USER` | `postgres` | Database username |
| | `SUPABASE_PASSWORD` | *(Required)* | Database password |
| | `DB_POOL_SIZE` | `5` | `asyncpg` max pool connections (`2`–`20`) |
| | `DB_TIMEOUT` | `30.0` | Connection / query timeout in seconds |
| | `DB_QUERY_CACHE_TTL` | `30.0` | L1 `QueryCache` TTL in seconds |
| | `DB_BULK_WRITE_INTERVAL_MS` | `500` | `BulkWriter` batch flush interval in milliseconds |
| **Webserver & Portal** | `WEBSERVER_ENABLED` | `true` | Enable embedded `aiohttp` server & Micro-Portal |
| | `WEBSERVER_HOST` | `0.0.0.0` | Bind host |
| | `WEBSERVER_PORT` | `8080` | Bind port |
| | `PORTAL_PUBLIC_URL` | `""` | Public base URL for `/portal` signed links (falls back to `CALENDAR_PUBLIC_URL`) |
| | `PORTAL_HMAC_SECRET` | *(derived)* | Dedicated HMAC-SHA256 signing secret for Micro-Portal tokens |
| | `CALENDAR_PUBLIC_URL` | `""` | Public base URL for `/calendar/{token}.ics` feeds |
| | `METRICS_AUTH_TOKEN` | `""` | Optional Bearer token protecting `GET /metrics` |
| | `TRUST_PROXY` | `false` | Trust `X-Forwarded-For` / `X-Forwarded-Proto` behind reverse proxy |
| **Localization & Defaults** | `DEFAULT_LANG` | `th` | Default language (`th`, `en`, `zh`, `ja`, `ko`, `es`, `ru`, `fr`, `de`) |
| | `DEFAULT_TIMEZONE` | `Asia/Bangkok` | Default IANA timezone |
| **Schedulers** | `REMINDER_INTERVAL_MIN` | `30` | Main deadline reminder loop interval (minutes) |
| | `DM_REMINDER_INTERVAL_MIN` | `15` | 24h/3h/1h DM threshold reminder interval (minutes) |
| | `RECURRING_INTERVAL_MIN` | `60` | Recurring task renewal interval (minutes) |
| | `OVERDUE_REMIND_HOURS` | `6` | Cooldown between repeated overdue reminders (hours) |
| | `DAILY_SUMMARY_ENABLED` | `true` | Enable daily digest scheduling |
| | `DAILY_SUMMARY_HOUR` | `8` | Default daily digest hour (local time) |
| **Rate Limits & Input** | `RATE_COMMANDS_PER_MIN` | `30` | Per-user slash command rate limit |
| | `RATE_TASKS_PER_HOUR` | `100` | Per-user task creation rate limit |
| | `RATE_SEARCHES_PER_MIN` | `10` | Per-user search rate limit |
| | `RATE_EXPORTS_PER_DAY` | `5` | Per-user export rate limit |
| | `RATE_BLOCK_SECONDS` | `300` | Cooldown block duration on rate-limit abuse |
| | `MAX_INPUT_LENGTH` | `2000` | General text input limit |
| | `MAX_TASK_NAME_LENGTH` | `200` | Maximum task title length |
| | `MAX_DESCRIPTION_LENGTH` | `2000` | Maximum task description length |
| **Monitoring** | `MONITORING_ENABLED` | `true` | Enable error tracking & health monitor |
| | `ADMIN_LOG_CHANNEL_ID` | `""` | Discord channel ID for critical bot alerts |
| | `ALERT_RATE_LIMIT_SEC` | `300` | Minimum interval between duplicate error alerts |
| | `HEALTH_CHECK_INTERVAL_MIN` | `15` | Health check probe cadence |
| **Optional Supabase** | `SUPABASE_URL` | `""` | Optional Supabase project URL (Storage / Realtime) |
| | `SUPABASE_KEY` | `""` | Optional Supabase service/anon key |
| | `SUPABASE_STORAGE_ENABLED` | `false` | Enable `/attach` file uploads to Supabase Storage |
| | `SUPABASE_STORAGE_BUCKET` | `task-attachments` | Storage bucket name |
| | `MAX_ATTACHMENT_SIZE_MB` | `15` | Max upload size per attachment |
| | `SUPABASE_STORAGE_ALLOWED_EXT` | *(presets)* | Comma-separated allowed file extensions |
| | `SUPABASE_REALTIME_ENABLED` | `false` | Enable Supabase Realtime CDC live dashboard sync |
| | `SUPABASE_REALTIME_DEBOUNCE_SEC` | `1.5` | Dashboard refresh debounce interval |
| | `SUPABASE_REALTIME_HEARTBEAT_SEC` | `30` | Realtime WebSocket heartbeat interval |
| | `SUPABASE_REALTIME_MAX_RECONNECT` | `10` | Max Realtime reconnect attempts |
| | `SUPABASE_REALTIME_RECONNECT_BASE_SEC` | `2.0` | Base exponential backoff delay for Realtime reconnects |

---

## 🧪 Automated Test Suite (74 Modules · 1,035 Passed)

Run the full offline test suite at any time (no live Discord token or external DB required):

```bash
python -m pytest -q
# Result: 1035 passed, 126 subtests passed
```

<details>
<summary><strong>View all 74 test modules grouped by domain</strong></summary>

| Domain | Count | Test Modules |
|---|:---:|---|
| **Gen 6.0 Pillars (1–14)** | 13 | `test_forecasting.py`, `test_nlp_heuristics.py`, `test_portal.py`, `test_focus_soundscapes.py`, `test_goals_habits.py`, `test_gamification_v3.py`, `test_visualization_studio.py`, `test_pillar9_governance.py`, `test_pillar10_automation_interchange.py`, `test_pillar11_ops_integrity.py`, `test_pillar12_ux_macros.py`, `test_pillar13_native_flow.py`, `test_pillar14_math_engine.py` |
| **Bugfix Audits & Perf/Stability** | 8 | `test_gen5_bugfixes.py`, `test_gen6_bugfixes_audit.py`, `test_gen6_bugfixes_audit_r2.py`, `test_perf_stability_1.py`, `test_perf_stability_2.py`, `test_system_bugfixes.py`, `test_system_bugfixes_2.py`, `test_system_bugfixes_3.py` |
| **Schema Migrations & SQL** | 11 | `test_migration_v36.py`, `test_migration_v37.py`, `test_migration_v38.py`, `test_migration_v39.py`, `test_migration_v40.py`, `test_migration_v41.py`, `test_migration_v42.py`, `test_migration_v43.py`, `test_migration_v44.py`, `test_sql_split.py`, `test_rls_policies.py` |
| **Core Tasks, Help & i18n** | 10 | `test_help_system.py`, `test_locales.py`, `test_date_parser_i18n.py`, `test_private_tasks.py`, `test_recurrence_rules.py`, `test_reminders.py`, `test_task_features.py`, `test_task_history.py`, `test_task_revisions.py`, `test_ux_improvements.py` |
| **Collaboration, Agile & CPM** | 8 | `test_agile_scrum.py`, `test_changelog.py`, `test_collaboration_scope.py`, `test_community_ecosystem.py`, `test_conflict_resolution.py`, `test_cpm_roadmap.py`, `test_custom_fields.py`, `test_project_permissions.py` |
| **Focus, Planning, Analytics & Viz** | 7 | `test_analytics.py`, `test_eisenhower_matrix.py`, `test_focus_mode.py`, `test_heuristics_dayplan.py`, `test_time_tracking.py`, `test_visualization_engine.py`, `test_weekly_retrospective.py` |
| **Gamification, Quests & Kudos** | 4 | `test_gamification.py`, `test_gamification_rpg.py`, `test_guild_quests.py`, `test_peer_kudos.py` |
| **Search, Automation, Knowledge & Ops** | 13 | `test_automation_engine.py`, `test_data_portability.py`, `test_discord_native.py`, `test_html_export.py`, `test_knowledge_base.py`, `test_pillar10.py`, `test_realtime.py`, `test_routine_workflows.py`, `test_saved_filters.py`, `test_search_recommendation.py`, `test_storage.py`, `test_theme_personalization.py`, `test_trash_recovery.py` |

</details>

---

## 📁 Project File Structure Tree

```text
to do list bot gen 2/
├── main.py                      # Entry point, 39-Cog loader, command sync & graceful lifecycle
├── requirements.txt             # Python dependencies (discord.py, asyncpg, aiohttp, Pillow, etc.)
├── .env.example                 # Environment variable template
├── README.md                    # This documentation (Gen 6.0 Current Production)
│
├── core/                        # config.py · database.py (Schema v64, 117 tables) · feature_flags.py · security.py · theme.py
├── handlers/                    # tasks_cog.py · task_views.py · settings_cog.py · reminders_cog.py · monitoring_cog.py · help_registry.py · help_ui.py
├── locales/                     # i18n.py + 9 language packs (th, en, zh, ja, ko, es, ru, fr, de — 1,399 keys each)
├── utils/                       # helpers.py (i18n date parser) · conflict_resolver.py · webserver.py (aiohttp)
├── monitoring/                  # logger_setup.py · audit_ledger.py (SHA-256) · profiler.py · health_monitor.py · error_tracker.py · alert_dispatcher.py · commands_log.py
│
├── native_flow/                 # Gen 6 P13: n8n-style DAG engine, sandbox, validator, blueprints, daemon, renderer, event_bus, math_nodes (14 files)
├── math_engine/                 # Gen 6 P14: 34 pure-Python algorithms — optimization, statistics, distributed, autonomous, cog (7 files)
├── portal/                      # Gen 6 P4: HMAC tokens, routes, self-contained HTML/SVG templates, graph_math, cog (8 files)
├── forecasting/                 # Gen 6 P2: Monte Carlo 10k sims, What-If DAG, EWMA/CUSUM drift, histogram renderer (6 files)
├── goals_habits/                # Gen 6 P6: Multi-tier OKRs, Habit Tracker 2.0, chains, calendar heatmap renderer (8 files)
├── study/                       # Gen 6 P9: SM-2+ Spaced Repetition flashcards & Ebbinghaus math (5 files)
│
├── analytics/                   # Gen 6 P1: 100% local SQL analytics, Cosinor/P² math_stats, Pillow renderer
├── focus/                       # Pomodoro, Voice Focus Rooms, 48kHz PCM audio_synth, Co-Op Lobbies, AFK guard
├── visualization/               # Pillow Studio: heatmap, sprint charts, studio_math, studio_renderers, sparklines
├── search_recommendation/       # FTS, Boolean parser, Pure-Python BM25+ local_nlp, adaptive_weights (MWU/Bandit)
├── heuristics/                  # MinHash+LSH dedup, merge_service, quick_parser, action_extractor, tag_suggester
├── gamification/                # RPG, Talent Trees, Focus Coins economy, Elo/Glicko-2 duels, Leagues, card_renderer, vacation
├── quests/                      # Guild Co-Op Quests, Turn-Based Boss Raids & boss_renderer
├── kudos/                       # Peer appreciation Kudos & gratitude leaderboards
│
├── collaboration/               # Shared projects, Kanban, RBAC, Peer Review, Forum & Scheduled Event sync
├── agile/                       # Epics, Sprints, Story Points, Velocity & Burndown
├── cpm_roadmap/                 # CPM Critical Path Engine, Milestones & Gantt PNG/ASCII renderer
├── standup/                     # Scheduled Daily Standup prompts & summaries
├── time_tracking/               # Stopwatch, time logs, capacity & cross-project contention
├── day_planner/                 # 0–1 Knapsack & Moore–Hodgson optimal daily scheduler
├── assignments/                 # Multi-assignee tracking & all_signoff completion gates
├── federation/                  # Cross-guild project federation with home-guild isolation
│
├── knowledge_base/              # Markdown Wiki, [[slug]] backlinks, graph_renderer, revisions, ADR & postmortems
├── changelog/                   # Conventional-commit Release Notes generator
├── custom_fields/               # Project-scoped JSONB custom metadata fields
├── organization/                # Categories, Smart List filters, Eisenhower Matrix, Checklists & Templates
├── automation/                  # ECA rules, 5-Field cron_parser, business_hours & SLA monitor
├── routine_workflows/           # Event-driven onboarding routines & dynamic variables
├── discord_native/              # bulk_cog, reaction_cog, ux_cog (macro/inbox/vote/my), dnd_service, vote_engine
├── task_features/               # Subtasks, dependencies, comments & interactive views
├── task_import/                 # CSV/JSON/ICS/Markdown importers & reusable blueprint_service
├── history_reporting/           # Audit history, Git-style diff/rollback & full .zip backup/restore
├── calendar_feed/               # RFC 5545 `.ics` calendar feed generator
├── recovery/                    # 30-day Recycle Bin, Archive Time-Travel & Smart Janitor
├── privacy/                     # GDPR Right-to-be-Forgotten erasure & anonymization
├── storage/                     # Optional Supabase Storage attachments
├── realtime/                    # Optional Supabase Realtime CDC dashboard tracker
├── recurrence/                  # Pure-Python recurrence rule engine
├── security_rls/                # Optional PostgreSQL Row Level Security migrations (4 SQL files)
└── tests/                       # 74 automated pytest modules (1,035 passed, 126 subtests passed)
```

---

<div align="center">
  <strong>To-Do List Discord Bot Gen 6.0</strong> — 100% Pure In-Bot Python · 14 Pillars · 133 Features · Schema v64 (117 Tables) · 39 Extensions · 313 Commands
</div>
