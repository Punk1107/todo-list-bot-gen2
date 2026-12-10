"""
portal/graph_math.py — Pure Python Graph Intelligence & Layout Engines for Feature 19.

Implements:
  - Feature 109: PageRank (Power Iteration with dangling-node redistribution)
                 + Brandes' Exact Betweenness Centrality O(V*E)
  - Feature 128: Louvain Modularity Community Detection (2-phase greedy ΔQ optimization)
  - Deterministic Layered DAG Layout (Epics -> Milestones -> Topological Task Ranks)

100% Python stdlib — zero networkx/scipy/Dagre external dependencies.
"""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Iterable, Sequence


# ── Feature 109: PageRank ─────────────────────────────────────────────────────

def compute_pagerank(
    node_ids: Sequence[str],
    directed_edges: Iterable[tuple[str, str]],
    *,
    damping: float = 0.85,
    tol: float = 1e-6,
    max_iter: int = 100,
) -> dict[str, float]:
    """
    Compute PageRank via power iteration with exact dangling-node mass redistribution.
    Returns {node_id: rank} summing to 1.0 (or {} for empty graph).
    """
    nodes = list(dict.fromkeys(node_ids))
    n = len(nodes)
    if n == 0:
        return {}
    if n == 1:
        return {nodes[0]: 1.0}

    node_set = set(nodes)
    out_adj: dict[str, list[str]] = {u: [] for u in nodes}
    in_adj: dict[str, list[str]] = {u: [] for u in nodes}

    seen_edges: set[tuple[str, str]] = set()
    for src, dst in directed_edges:
        if src in node_set and dst in node_set and src != dst and (src, dst) not in seen_edges:
            seen_edges.add((src, dst))
            out_adj[src].append(dst)
            in_adj[dst].append(src)

    out_deg = {u: len(out_adj[u]) for u in nodes}
    dangling = [u for u in nodes if out_deg[u] == 0]

    rank = {u: 1.0 / n for u in nodes}
    base = (1.0 - damping) / n

    for _ in range(max_iter):
        dangling_sum = sum(rank[u] for u in dangling)
        dangling_share = damping * dangling_sum / n
        new_rank: dict[str, float] = {}
        diff = 0.0
        for u in nodes:
            in_sum = sum(rank[p] / out_deg[p] for p in in_adj[u])
            val = base + dangling_share + damping * in_sum
            new_rank[u] = val
            diff += abs(val - rank[u])
        rank = new_rank
        if diff < tol:
            break

    total = sum(rank.values())
    if total > 0:
        rank = {u: v / total for u, v in rank.items()}
    return rank


# ── Feature 109: Brandes' Exact Betweenness Centrality ────────────────────────

def compute_brandes_betweenness(
    node_ids: Sequence[str],
    edges: Iterable[tuple[str, str]],
    *,
    directed: bool = False,
    normalized: bool = True,
) -> dict[str, float]:
    """
    Exact Brandes' Algorithm for unweighted Betweenness Centrality in O(V * E).
    Defaults to undirected structural flow (so bridge tasks connecting upstream
    blockers to downstream dependents or connecting clusters stand out clearly).
    """
    nodes = list(dict.fromkeys(node_ids))
    n = len(nodes)
    if n == 0:
        return {}

    node_set = set(nodes)
    adj: dict[str, list[str]] = {u: [] for u in nodes}
    seen: set[tuple[str, str]] = set()

    for u, v in edges:
        if u not in node_set or v not in node_set or u == v:
            continue
        if directed:
            if (u, v) not in seen:
                seen.add((u, v))
                adj[u].append(v)
        else:
            key = (u, v) if u < v else (v, u)
            if key not in seen:
                seen.add(key)
                adj[u].append(v)
                adj[v].append(u)

    cb: dict[str, float] = {u: 0.0 for u in nodes}

    for s in nodes:
        stack: list[str] = []
        pred: dict[str, list[str]] = {w: [] for w in nodes}
        sigma: dict[str, float] = {w: 0.0 for w in nodes}
        dist: dict[str, int] = {w: -1 for w in nodes}

        sigma[s] = 1.0
        dist[s] = 0
        queue: deque[str] = deque([s])

        while queue:
            v = queue.popleft()
            stack.append(v)
            dv = dist[v]
            for w in adj[v]:
                if dist[w] < 0:
                    queue.append(w)
                    dist[w] = dv + 1
                if dist[w] == dv + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)

        delta: dict[str, float] = {w: 0.0 for w in nodes}
        while stack:
            w = stack.pop()
            if sigma[w] > 0:
                coeff = (1.0 + delta[w]) / sigma[w]
                for v in pred[w]:
                    delta[v] += sigma[v] * coeff
            if w != s:
                cb[w] += delta[w]

    if not directed:
        for u in nodes:
            cb[u] *= 0.5

    if normalized and n > 2:
        scale = 1.0 / ((n - 1) * (n - 2)) if directed else 2.0 / ((n - 1) * (n - 2))
        for u in nodes:
            cb[u] *= scale

    return cb


# ── Feature 128: Louvain Modularity Community Detection ───────────────────────

def _modularity_score(
    adj: dict[str, dict[str, float]],
    community: dict[str, int],
    two_m: float,
) -> float:
    if two_m <= 0.0:
        return 0.0
    comm_in: dict[int, float] = defaultdict(float)
    comm_tot: dict[int, float] = defaultdict(float)
    for u, nbrs in adj.items():
        cu = community[u]
        deg_u = sum(nbrs.values())
        comm_tot[cu] += deg_u
        for v, w in nbrs.items():
            if community[v] == cu:
                comm_in[cu] += w
    q = 0.0
    for c in comm_tot:
        q += (comm_in[c] / two_m) - (comm_tot[c] / two_m) ** 2
    return round(q, 6)


def compute_louvain_communities(
    node_ids: Sequence[str],
    weighted_edges: Iterable[tuple[str, str, float]],
    *,
    max_passes: int = 20,
    min_gain: float = 1e-7,
) -> tuple[dict[str, int], float]:
    """
    Pure Python Louvain Modularity community detection (2-phase greedy ΔQ optimization).
    Returns (node_to_cluster_id, modularity_Q) with deterministic consecutive cluster IDs 0..K-1.
    """
    nodes = list(dict.fromkeys(node_ids))
    if not nodes:
        return {}, 0.0

    node_set = set(nodes)
    # Build undirected weighted adjacency (accumulate parallel edges)
    base_adj: dict[str, dict[str, float]] = {u: defaultdict(float) for u in nodes}
    for u, v, w in weighted_edges:
        weight = float(w)
        if u not in node_set or v not in node_set or weight <= 0:
            continue
        if u == v:
            base_adj[u][u] += weight
        else:
            base_adj[u][v] += weight
            base_adj[v][u] += weight

    two_m = sum(sum(nbrs.values()) for nbrs in base_adj.values())
    if two_m <= 0.0:
        # Disconnected singleton graph -> each node in its own cluster (cap display palette externally)
        return {u: idx for idx, u in enumerate(nodes)}, 0.0

    # Hierarchical super-node tracking
    cur_nodes = list(nodes)
    cur_adj: dict[str, dict[str, float]] = {u: dict(base_adj[u]) for u in cur_nodes}
    members: dict[str, list[str]] = {u: [u] for u in cur_nodes}

    for _level in range(6):
        comm: dict[str, int] = {u: i for i, u in enumerate(cur_nodes)}
        node_deg: dict[str, float] = {u: sum(cur_adj[u].values()) for u in cur_nodes}
        comm_tot: dict[int, float] = {comm[u]: node_deg[u] for u in cur_nodes}

        level_improved = False
        for _pass in range(max_passes):
            moved = False
            for u in cur_nodes:
                cu = comm[u]
                ki = node_deg[u]
                if ki <= 0:
                    continue

                # Compute weights from u to each neighboring community (excluding self-loop)
                nbr_comm_w: dict[int, float] = defaultdict(float)
                self_loop_w = cur_adj[u].get(u, 0.0)
                for v, w in cur_adj[u].items():
                    if v != u:
                        nbr_comm_w[comm[v]] += w

                # Temporarily remove u from cu
                comm_tot[cu] -= ki
                k_i_in_cur = nbr_comm_w.get(cu, 0.0)
                removal_loss = k_i_in_cur - (comm_tot[cu] * ki) / two_m

                best_c = cu
                best_gain = 0.0

                for candidate_c, k_i_in in sorted(nbr_comm_w.items()):
                    if candidate_c == cu:
                        continue
                    gain = (k_i_in - (comm_tot[candidate_c] * ki) / two_m) - removal_loss
                    if gain > best_gain + min_gain:
                        best_gain = gain
                        best_c = candidate_c

                comm[u] = best_c
                comm_tot[best_c] += ki
                if best_c != cu:
                    moved = True
                    level_improved = True
                _ = self_loop_w  # preserved during coarsening below

            if not moved:
                break

        if not level_improved:
            break

        # Phase 2: Coarsen graph by collapsing each community into a super-node
        groups: dict[int, list[str]] = defaultdict(list)
        for u in cur_nodes:
            groups[comm[u]].append(u)

        if len(groups) == len(cur_nodes):
            break

        new_nodes: list[str] = []
        new_members: dict[str, list[str]] = {}
        old_to_super: dict[str, str] = {}

        for idx, cid in enumerate(sorted(groups.keys())):
            sname = f"__c{idx}"
            new_nodes.append(sname)
            agg_members: list[str] = []
            for old_u in groups[cid]:
                old_to_super[old_u] = sname
                agg_members.extend(members[old_u])
            new_members[sname] = agg_members

        new_adj: dict[str, dict[str, float]] = {s: defaultdict(float) for s in new_nodes}
        for u in cur_nodes:
            su = old_to_super[u]
            for v, w in cur_adj[u].items():
                sv = old_to_super[v]
                new_adj[su][sv] += w

        cur_nodes = new_nodes
        cur_adj = {s: dict(new_adj[s]) for s in new_nodes}
        members = new_members

    # Map original nodes to deterministic consecutive cluster IDs ordered by size desc
    sorted_groups = sorted(
        members.values(),
        key=lambda grp: (-len(grp), grp[0]),
    )
    final_comm: dict[str, int] = {}
    for cid, grp in enumerate(sorted_groups):
        for orig in grp:
            final_comm[orig] = cid

    q = _modularity_score(base_adj, final_comm, two_m)
    return final_comm, q


# ── Deterministic Layered DAG Layout ──────────────────────────────────────────

def compute_layered_layout(
    node_kinds: dict[str, str],
    task_dep_edges: Iterable[tuple[str, str]],
    *,
    col_spacing: float = 250.0,
    row_spacing: float = 96.0,
    pad_x: float = 120.0,
    pad_y: float = 76.0,
) -> tuple[dict[str, tuple[int, float, float]], int, int]:
    """
    Compute deterministic (layer, x, y) coordinates for Epic -> Milestone -> Task DAG.
      - Layer 0: Epics
      - Layer 1: Milestones
      - Layer 2+: Tasks ranked by Kahn's topological depth on dependency edges (cycle-safe)
    Returns (coords_by_node_id, canvas_width, canvas_height).
    """
    epics = sorted(nid for nid, k in node_kinds.items() if k == "epic")
    milestones = sorted(nid for nid, k in node_kinds.items() if k == "milestone")
    tasks = sorted(nid for nid, k in node_kinds.items() if k == "task")

    layers: dict[str, int] = {}
    base_task_layer = 0
    if epics:
        for nid in epics:
            layers[nid] = 0
        base_task_layer += 1
    if milestones:
        for nid in milestones:
            layers[nid] = base_task_layer
        base_task_layer += 1

    # Kahn topological depth for task nodes (src -> dst means src blocks dst)
    task_set = set(tasks)
    adj: dict[str, list[str]] = {t: [] for t in tasks}
    indeg: dict[str, int] = {t: 0 for t in tasks}
    seen: set[tuple[str, str]] = set()
    for src, dst in task_dep_edges:
        if src in task_set and dst in task_set and src != dst and (src, dst) not in seen:
            seen.add((src, dst))
            adj[src].append(dst)
            indeg[dst] += 1

    depth: dict[str, int] = {t: 0 for t in tasks}
    q: deque[str] = deque(sorted(t for t in tasks if indeg[t] == 0))
    visited = 0
    while q:
        u = q.popleft()
        visited += 1
        for v in adj[u]:
            if depth[u] + 1 > depth[v]:
                depth[v] = depth[u] + 1
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)

    # Graceful fallback for nodes involved in dependency cycles
    if visited < len(tasks):
        max_d = max(depth.values(), default=0)
        for t in tasks:
            if indeg[t] > 0:
                depth[t] = max_d + 1

    for t in tasks:
        layers[t] = base_task_layer + depth[t]

    by_layer: dict[int, list[str]] = defaultdict(list)
    for nid, lyr in layers.items():
        by_layer[lyr].append(nid)

    max_rows = max((len(v) for v in by_layer.values()), default=1)
    num_layers = max(by_layer.keys(), default=0) + 1

    canvas_w = max(920, int(pad_x * 2 + max(0, num_layers - 1) * col_spacing + 180))
    canvas_h = max(540, int(pad_y * 2 + max(0, max_rows - 1) * row_spacing + 80))

    coords: dict[str, tuple[int, float, float]] = {}
    for lyr in sorted(by_layer.keys()):
        col_nodes = sorted(by_layer[lyr])
        count = len(col_nodes)
        total_span = (count - 1) * row_spacing
        start_y = max(pad_y, (canvas_h - total_span) / 2.0)
        x = pad_x + lyr * col_spacing
        for idx, nid in enumerate(col_nodes):
            y = start_y + idx * row_spacing
            coords[nid] = (lyr, round(x, 1), round(y, 1))

    return coords, canvas_w, canvas_h
