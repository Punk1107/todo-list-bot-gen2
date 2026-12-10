"""
tests/test_portal.py — Comprehensive verification suite for Gen 6.0 Pillar 4 Micro-Portal.

Covers:
  - Ephemeral HMAC-SHA256 tokens & rotatable SHA-256 hashed tokens
  - Feature 109 (PageRank + Brandes' Betweenness Centrality) & Feature 128 (Louvain Modularity)
  - Layered DAG Layout (including cycle safety)
  - Self-contained HTML5/CSS3/SVG/Atom/RSS/Invoice/Badge templates, <3KB JS guard & XSS protection
  - Live aiohttp TestClient tests for all 6 HTTP endpoints + security headers + rate limiting
  - Schema v53 & Discord /portal URL validation
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
import xml.etree.ElementTree as ET

from aiohttp.test_utils import TestClient, TestServer
import pytest

from core.database import SCHEMA_VERSION, _KNOWN_TABLES
from portal.cog import _resolve_public_base_url
from portal.graph_math import (
    compute_brandes_betweenness,
    compute_layered_layout,
    compute_louvain_communities,
    compute_pagerank,
)
from portal.models import (
    BadgeMetricData,
    BoardTaskItem,
    BoardViewData,
    FeedData,
    FeedItem,
    GraphEdge,
    GraphNode,
    GraphViewData,
    InvoiceLineItem,
    InvoiceMemberSubtotal,
    InvoiceViewData,
    RotatableTokenRecord,
    StatusBlockerItem,
    StatusMilestoneItem,
    StatusPageData,
)
from portal.routes import _reset_rate_limiter_for_tests, check_portal_ip_rate_limit
from portal.templates import (
    GRAPH_INTERACTIVE_JS,
    render_badge_svg,
    render_board_html,
    render_feed_xml,
    render_graph_html,
    render_invoice_html,
    render_status_html,
)
from portal.tokens import (
    PortalTokenError,
    create_raw_token,
    hash_portal_token,
    sign_ephemeral_token,
    verify_ephemeral_token,
)
from utils.webserver import _build_app


# ── 1. Schema & Config Verification ──────────────────────────────────────────

def test_schema_v53_and_known_tables() -> None:
    assert SCHEMA_VERSION >= 53
    assert "portal_tokens" in _KNOWN_TABLES


def test_resolve_public_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORTAL_PUBLIC_URL", "https://portal.example.com/")
    assert _resolve_public_base_url() == "https://portal.example.com"

    monkeypatch.setenv("PORTAL_PUBLIC_URL", "http://localhost:8080")
    assert _resolve_public_base_url() == "http://localhost:8080"

    monkeypatch.setenv("PORTAL_PUBLIC_URL", "http://insecure.example.com")
    monkeypatch.delenv("CALENDAR_PUBLIC_URL", raising=False)
    assert _resolve_public_base_url() is None

    monkeypatch.setenv("PORTAL_PUBLIC_URL", "https://portal.example.com/nested?x=1")
    assert _resolve_public_base_url() is None


# ── 2. Dual-Tier Token Security Tests ────────────────────────────────────────

def test_ephemeral_hmac_roundtrip_tamper_expiry_and_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORTAL_HMAC_SECRET", "unit-test-portal-secret-key")
    t0 = 1_700_000_000
    tok, exp = sign_ephemeral_token(
        "board",
        "123456",
        guild_id="999",
        project_id=7,
        opts={"view": "gantt"},
        ttl_seconds=900,
        now=t0,
    )
    assert exp == t0 + 900

    payload = verify_ephemeral_token(tok, "board", now=t0 + 100)
    assert payload.uid == "123456"
    assert payload.gid == "999"
    assert payload.pid == 7
    assert payload.opts["view"] == "gantt"

    # Wrong kind rejected
    with pytest.raises(PortalTokenError) as exc_kind:
        verify_ephemeral_token(tok, "graph", now=t0 + 100)
    assert exc_kind.value.reason == "wrong_kind"

    # Expired token rejected
    with pytest.raises(PortalTokenError) as exc_exp:
        verify_ephemeral_token(tok, "board", now=t0 + 901)
    assert exc_exp.value.reason == "expired"

    # Tampered signature rejected
    p_part, s_part = tok.split(".")
    flipped = ("A" if s_part[0] != "A" else "B") + s_part[1:]
    with pytest.raises(PortalTokenError) as exc_sig:
        verify_ephemeral_token(f"{p_part}.{flipped}", "board", now=t0 + 100)
    assert exc_sig.value.reason == "invalid"


def test_rotatable_token_hashing() -> None:
    t1 = create_raw_token()
    t2 = create_raw_token()
    assert t1 != t2
    assert len(hash_portal_token(t1)) == 64
    assert hash_portal_token(t1) != hash_portal_token(t2)


# ── 3. Graph Math Engines (Feature 109 & Feature 128) ────────────────────────

def test_pagerank_hub_ordering_and_cycle_safety() -> None:
    nodes = ["A", "B", "C", "HUB"]
    edges = [("A", "HUB"), ("B", "HUB"), ("C", "HUB"), ("HUB", "A")]
    pr = compute_pagerank(nodes, edges)
    assert abs(sum(pr.values()) - 1.0) < 1e-4
    assert pr["HUB"] > pr["B"]
    assert pr["HUB"] > pr["C"]
    assert compute_pagerank([], []) == {}


def test_brandes_betweenness_identifies_bridge_bottleneck() -> None:
    # Barbell graph: (A1-A2-A3) -- BRIDGE -- (B1-B2-B3)
    nodes = ["A1", "A2", "A3", "BRIDGE", "B1", "B2", "B3"]
    edges = [
        ("A1", "A2"), ("A2", "A3"), ("A1", "A3"),
        ("A3", "BRIDGE"), ("BRIDGE", "B1"),
        ("B1", "B2"), ("B2", "B3"), ("B1", "B3"),
    ]
    bc = compute_brandes_betweenness(nodes, edges, directed=False, normalized=True)
    top_node = max(bc, key=lambda k: bc[k])
    assert top_node == "BRIDGE"
    assert bc["BRIDGE"] > bc["A1"]
    assert bc["BRIDGE"] > bc["B3"]


def test_louvain_modularity_detects_two_cliques() -> None:
    c1 = ["c1_a", "c1_b", "c1_c", "c1_d"]
    c2 = ["c2_a", "c2_b", "c2_c", "c2_d"]
    nodes = c1 + c2
    weighted_edges: list[tuple[str, str, float]] = []
    # Dense internal cliques
    for grp in (c1, c2):
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                weighted_edges.append((grp[i], grp[j], 3.0))
    # Single weak bridge between cliques
    weighted_edges.append(("c1_d", "c2_a", 0.5))

    comm, mod_q = compute_louvain_communities(nodes, weighted_edges)
    assert mod_q > 0.3
    assert len({comm[n] for n in c1}) == 1
    assert len({comm[n] for n in c2}) == 1
    assert comm["c1_a"] != comm["c2_a"]


def test_layered_dag_layout_handles_hierarchy_and_cycles() -> None:
    kinds = {
        "epic:1": "epic",
        "ms:1": "milestone",
        "task:1": "task",
        "task:2": "task",
        "task:3": "task",
    }
    # Intentional cycle between task:2 and task:3
    coords, w, h = compute_layered_layout(
        kinds,
        [("task:1", "task:2"), ("task:2", "task:3"), ("task:3", "task:2")],
    )
    assert w >= 920 and h >= 540
    assert coords["epic:1"][0] == 0
    assert coords["ms:1"][0] == 1
    assert coords["task:1"][0] == 2
    assert coords["task:2"][0] >= 3


# ── 4. Templates, <3KB Inline JS Budget & XSS Escaping ───────────────────────

def test_graph_inline_js_strictly_under_3kb() -> None:
    js_bytes = len(GRAPH_INTERACTIVE_JS.encode("utf-8"))
    assert js_bytes < 3072, f"Inline graph JS too large: {js_bytes} bytes (limit 3072)"


def test_all_templates_escape_xss_and_stay_zero_cdn() -> None:
    xss = '<script>alert("xss")</script><img src=x onerror=alert(1)>'
    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=15)

    # Feature 17: Board
    board = BoardViewData(
        title=f"Project {xss}",
        subtitle="Subtitle",
        scope_label="Project #1",
        default_view="kanban",
        tasks=(
            BoardTaskItem(
                task_id=42,
                title=f"Fix {xss}",
                status="In_Progress",
                priority=6,
                created_at=now - timedelta(days=2),
                deadline=now + timedelta(days=2),
                story_points=5,
                estimated_hours=3.5,
                category=xss,
            ),
        ),
        generated_at=now,
        expires_at=exp,
    )
    board_html = render_board_html(board)
    assert "<script>alert(" not in board_html
    assert "&lt;script&gt;alert(" in board_html
    assert "cdn." not in board_html.lower()

    # Feature 18: Status Page
    status = StatusPageData(
        project_id=1,
        project_name=f"Core {xss}",
        project_emoji="🚀",
        accent_color="#5865F2",
        overall_status="At Risk",
        sla_compliance_pct=96.5,
        sla_total=20,
        sla_breached=1,
        sla_at_risk=1,
        open_tasks=5,
        completed_tasks=15,
        milestones=(StatusMilestoneItem(1, f"M1 {xss}", now + timedelta(days=5), "active", 4, 2),),
        blockers=(StatusBlockerItem(42, f"Blocked {xss}", 7, "Blocked", 2, now + timedelta(days=1)),),
        bot_healthy=True,
        db_latency_ms=12.4,
        discord_latency_ms=45.0,
        uptime_s=7200.0,
        generated_at=now,
    )
    status_html = render_status_html(status)
    assert "<meta http-equiv='refresh' content='60'>" in status_html
    assert "<script>alert(" not in status_html

    # Feature 19: Graph SVG
    graph = GraphViewData(
        project_id=1,
        project_name=f"Graph {xss}",
        nodes=(
            GraphNode("epic:1", "epic", f"Epic {xss}", "open", 0, 0, 120.0, 200.0, 0.4, 0.2, 0.7, 0, True, 0, 1),
            GraphNode("task:42", "task", f"Task {xss}", "Pending", 6, 1, 370.0, 200.0, 0.6, 0.8, 1.0, 0, True, 1, 0),
        ),
        edges=(GraphEdge("epic:1", "task:42", "dependency"),),
        width=920,
        height=540,
        modularity_q=0.42,
        cluster_count=1,
        top_bottlenecks=("task:42",),
        generated_at=now,
        expires_at=exp,
    )
    graph_html = render_graph_html(graph)
    assert "<script>alert(" not in graph_html
    assert "<svg id='g'" in graph_html

    # Feature 20: Atom & RSS XML
    feed = FeedData(
        feed_id="urn:todobot:feed:test",
        title=f"Feed {xss}",
        subtitle="Sub",
        updated_at=now,
        items=(FeedItem("urn:1", f"Due {xss}", f"Note {xss}", "deadline", now),),
        self_url="https://example.com/feed/abc.xml",
    )
    atom_xml, atom_ct = render_feed_xml(feed, fmt="atom")
    rss_xml, rss_ct = render_feed_xml(feed, fmt="rss")
    assert atom_ct == "application/atom+xml"
    assert rss_ct == "application/rss+xml"
    assert ET.fromstring(atom_xml).tag.endswith("feed")
    assert ET.fromstring(rss_xml).tag == "rss"

    # Feature 21: Invoice Print View
    inv = InvoiceViewData(
        invoice_number="INV-P1-20261210",
        project_id=1,
        project_name=f"Client {xss}",
        currency="THB",
        budget=50000.0,
        period_days=30,
        period_start=now - timedelta(days=30),
        period_end=now,
        billable_only=True,
        total_billable_hours=10.0,
        total_non_billable_hours=2.0,
        total_amount=15000.0,
        member_subtotals=(InvoiceMemberSubtotal("u1", "User u1", 10.0, 2.0, 1500.0, 15000.0),),
        line_items=(InvoiceLineItem(1, now, 42, f"Work {xss}", "u1", "User u1", 10.0, True, 1500.0, 15000.0, xss),),
        generated_at=now,
        expires_at=exp,
    )
    inv_html = render_invoice_html(inv)
    assert "@media print" in inv_html
    assert "window.print()" in inv_html
    assert "<script>alert(" not in inv_html

    # Feature 22: SVG Badge
    badge_svg = render_badge_svg(BadgeMetricData("sla", f"SLA {xss}", "99.4%", "#2ea043"))
    root = ET.fromstring(badge_svg)
    assert root.tag.endswith("svg")
    assert "shields.io" not in badge_svg


# ── 5. Live aiohttp HTTP Endpoint Tests ──────────────────────────────────────

@pytest.mark.asyncio
async def test_all_portal_http_routes_and_security_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORTAL_HMAC_SECRET", "http-route-test-secret")
    _reset_rate_limiter_for_tests()

    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=15)

    sample_board = BoardViewData(
        title="📁 Alpha",
        subtitle="Live",
        scope_label="Project #1",
        default_view="kanban",
        tasks=(BoardTaskItem(1, "Ship Portal", "In_Progress", 5, now, now + timedelta(days=1)),),
        generated_at=now,
        expires_at=exp,
    )
    sample_status = StatusPageData(
        project_id=1,
        project_name="Alpha",
        project_emoji="🚀",
        accent_color="#5865F2",
        overall_status="Operational",
        sla_compliance_pct=99.4,
        sla_total=10,
        sla_breached=0,
        sla_at_risk=0,
        open_tasks=2,
        completed_tasks=8,
        milestones=(),
        blockers=(),
        bot_healthy=True,
        db_latency_ms=8.0,
        discord_latency_ms=30.0,
        uptime_s=3600.0,
        generated_at=now,
    )
    sample_graph = GraphViewData(
        project_id=1,
        project_name="Alpha",
        nodes=(GraphNode("task:1", "task", "#1 Core", "Pending", 5, 0, 120.0, 200.0, 1.0, 0.0, 1.0, 0, True),),
        edges=(),
        width=920,
        height=540,
        modularity_q=0.0,
        cluster_count=1,
        top_bottlenecks=("task:1",),
        generated_at=now,
        expires_at=exp,
    )
    sample_feed = FeedData(
        feed_id="urn:todobot:feed:project:1",
        title="Alpha Feed",
        subtitle="Updates",
        updated_at=now,
        items=(FeedItem("urn:1", "Deadline #1", "Due tomorrow", "deadline", now),),
    )
    sample_invoice = InvoiceViewData(
        invoice_number="INV-P1-20261210",
        project_id=1,
        project_name="Alpha",
        currency="THB",
        budget=20000.0,
        period_days=30,
        period_start=now - timedelta(days=30),
        period_end=now,
        billable_only=True,
        total_billable_hours=5.0,
        total_non_billable_hours=0.0,
        total_amount=5000.0,
        member_subtotals=(),
        line_items=(),
        generated_at=now,
        expires_at=exp,
    )

    board_tok, _ = sign_ephemeral_token("board", "u1", project_id=1)
    graph_tok, _ = sign_ephemeral_token("graph", "u1", project_id=1)
    inv_tok, _ = sign_ephemeral_token("invoice", "u1", project_id=1, opts={"days": 30, "billable_only": True})
    expired_tok, _ = sign_ephemeral_token("board", "u1", project_id=1, now=1_600_000_000, ttl_seconds=60)

    async def fake_resolve(tok: str, expected_type: str):
        if tok == "valid-rotatable-token-123456":
            return RotatableTokenRecord(1, expected_type, "u1", "g1", 1)
        return None

    app = _build_app()
    async with TestClient(TestServer(app)) as client:
        with (
            patch("portal.routes.build_board_data", new=AsyncMock(return_value=sample_board)),
            patch("portal.routes.build_status_page_data", new=AsyncMock(return_value=sample_status)),
            patch("portal.routes.build_graph_data", new=AsyncMock(return_value=sample_graph)),
            patch("portal.routes.build_feed_data", new=AsyncMock(return_value=sample_feed)),
            patch("portal.routes.build_invoice_data", new=AsyncMock(return_value=sample_invoice)),
            patch("portal.routes.build_badge_metric", new=AsyncMock(return_value=BadgeMetricData("sla", "SLA", "99.4%", "#2ea043"))),
            patch("portal.routes.resolve_rotatable_token", side_effect=fake_resolve),
        ):
            # 17. /portal/board
            r = await client.get(f"/portal/board?token={board_tok}")
            assert r.status == 200
            assert "text/html" in r.headers["Content-Type"]
            assert "default-src 'none'" in r.headers["Content-Security-Policy"]
            assert r.headers["X-Frame-Options"] == "DENY"
            assert "Ship Portal" in await r.text()

            # Expired & wrong-kind -> 401
            r_exp = await client.get(f"/portal/board?token={expired_tok}")
            assert r_exp.status == 401
            r_wrong = await client.get(f"/portal/graph?token={board_tok}")
            assert r_wrong.status == 401

            # 18. /portal/status/{token}
            r_st = await client.get("/portal/status/valid-rotatable-token-123456")
            assert r_st.status == 200
            body_st = await r_st.text()
            assert "99.4%" in body_st
            assert "http-equiv='refresh'" in body_st

            r_st404 = await client.get("/portal/status/revoked-token-000000")
            assert r_st404.status == 404

            # 19. /portal/graph
            r_g = await client.get(f"/portal/graph?token={graph_tok}")
            assert r_g.status == 200
            assert "<svg id='g'" in await r_g.text()

            # 20. /feed/{token}.xml (Atom + RSS)
            r_atom = await client.get("/feed/valid-rotatable-token-123456.xml")
            assert r_atom.status == 200
            assert "application/atom+xml" in r_atom.headers["Content-Type"]
            assert ET.fromstring(await r_atom.text()).tag.endswith("feed")

            r_rss = await client.get("/feed/valid-rotatable-token-123456.xml?format=rss")
            assert r_rss.status == 200
            assert "application/rss+xml" in r_rss.headers["Content-Type"]
            assert ET.fromstring(await r_rss.text()).tag == "rss"

            # 21. /portal/invoice
            r_inv = await client.get(f"/portal/invoice?token={inv_tok}")
            assert r_inv.status == 200
            inv_txt = await r_inv.text()
            assert "@media print" in inv_txt
            assert "INV-P1-20261210" in inv_txt

            # 22. /badge/{token}/{metric}.svg
            r_b = await client.get("/badge/valid-rotatable-token-123456/sla.svg")
            assert r_b.status == 200
            assert "image/svg+xml" in r_b.headers["Content-Type"]
            assert "max-age=60" in r_b.headers["Cache-Control"]
            assert ET.fromstring(await r_b.text()).tag.endswith("svg")

            r_b400 = await client.get("/badge/valid-rotatable-token-123456/unknown.svg")
            assert r_b400.status == 400


def test_portal_ip_rate_limiter() -> None:
    _reset_rate_limiter_for_tests()
    for _ in range(3):
        assert check_portal_ip_rate_limit("10.0.0.1", limit=3) is True
    assert check_portal_ip_rate_limit("10.0.0.1", limit=3) is False
    assert check_portal_ip_rate_limit("10.0.0.2", limit=3) is True
    _reset_rate_limiter_for_tests()
