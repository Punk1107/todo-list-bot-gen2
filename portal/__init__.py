"""
portal — Gen 6.0 Pillar 4: Pure In-Process aiohttp Micro-Portal & Signed Web Views.

Zero third-party web frameworks, zero external CDNs, zero external badge services.
Provides:
  - Feature 17: HMAC-Signed Ephemeral Web Kanban & Gantt Viewer (/portal board)
  - Feature 18: Guild SLA & Project Health Status Page (/portal status)
  - Feature 19: Interactive SVG Mindmap & Dependency Explorer (/portal graph)
                powered by Feature 109 (PageRank + Brandes Betweenness) & Feature 128 (Louvain Modularity)
  - Feature 20: Authenticated RSS / Atom 2.0 Activity & Deadline Feed (/portal rss)
  - Feature 21: Client Timesheet & Invoice Web Print View (/portal invoice)
  - Feature 22: Dynamic SVG Status Badges (/portal badge)
"""
from __future__ import annotations

from portal.routes import register_portal_routes

__all__ = ["register_portal_routes"]
