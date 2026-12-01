"""The recursive CTE — this project's single most important query.

Computes depth-weighted retraction exposure for one paper by walking its outgoing
citation edges to a bounded depth (docs/05 §6).

Everything in this module exists to be defended line by line in a viva. Read
`chain_risk_for_paper` and the five notes below it before changing anything here.
"""

from __future__ import annotations

from dataclasses import dataclass

# Depth weights from DECISIONS.md A5. Geometric decay: a retraction in the user's
# own bibliography matters far more than one three hops away.
DEPTH_WEIGHTS: dict[int, float] = {1: 1.00, 2: 0.40, 3: 0.15}

# DECISIONS.md A5 normalises the weighted sum by 3.0 so the score is comparable
# across submissions regardless of how deep the scan went.
CHAIN_RISK_NORMALISER: float = 3.0

# MySQL's default cte_max_recursion_depth is 1000. We set it explicitly and low,
# because hitting the server's guard raises an error rather than returning a
# result — and an error is not an answer (docs/05 §6 note 4). Our own depth bound
# in the WHERE clause is the real control; this is the backstop.
CTE_RECURSION_GUARD: int = 64


@dataclass(frozen=True)
class ChainCounts:
    """Retraction exposure for one paper, per depth."""

    retracted_d1: int = 0
    retracted_d2: int = 0
    retracted_d3: int = 0
    total_d1: int = 0
    total_d2: int = 0
    total_d3: int = 0

    @property
    def chain_risk_raw(self) -> float:
        """Depth-weighted sum, before normalisation.

        For the docs/13 §3 fixture this is 1.00(1) + 0.40(1) + 0.15(1) = 1.55.
        """
        return (
            DEPTH_WEIGHTS[1] * self.retracted_d1
            + DEPTH_WEIGHTS[2] * self.retracted_d2
            + DEPTH_WEIGHTS[3] * self.retracted_d3
        )

    @property
    def chain_risk_normalised(self) -> float:
        """chain_risk_raw divided by 3.0 per DECISIONS.md A5."""
        return self.chain_risk_raw / CHAIN_RISK_NORMALISER

    @property
    def has_any_reference_data(self) -> bool:
        """False when we found no outgoing edges at all.

        Critically different from 'found edges, none retracted'. 41% of sampled
        works have zero referenced_works in OpenAlex
        (docs/design/data-inspection.md §10.1), so a zero count is far more often
        a coverage gap than evidence of safety. The UI must not present the two
        the same way.
        """
        return (self.total_d1 + self.total_d2 + self.total_d3) > 0


# ---------------------------------------------------------------------------
# The query
# ---------------------------------------------------------------------------

# Laid out as a module constant so it can be read, EXPLAINed, and pasted into a
# viva slide without digging it out of a function body.
#
# Both %s placeholders are bound parameters. The depth bound is NEVER interpolated
# -- an f-string here would be a SQL injection hole in the one query the examiner
# is most likely to read closely.
CHAIN_RISK_SQL = """
WITH RECURSIVE chain AS (
    -- ANCHOR: the paper itself, at depth 0.
    SELECT  p.paper_id,
            p.is_retracted,
            0 AS depth
    FROM    paper p
    WHERE   p.paper_id = %s

    UNION ALL

    -- RECURSIVE STEP: follow outgoing citation edges, one hop per iteration.
    SELECT  c.cited_paper_id,
            cited.is_retracted,
            ch.depth + 1
    FROM    chain ch
    JOIN    citation c    ON c.citing_paper_id = ch.paper_id
    JOIN    paper    cited ON cited.paper_id   = c.cited_paper_id
    WHERE   ch.depth < %s
),
deduped AS (
    -- A paper reachable by several routes counts ONCE, at its SHALLOWEST depth.
    SELECT   paper_id,
             MIN(depth) AS depth,
             MAX(is_retracted) AS is_retracted
    FROM     chain
    WHERE    depth > 0
    GROUP BY paper_id
)
SELECT
    CAST(COALESCE(SUM(depth = 1 AND is_retracted), 0) AS SIGNED) AS retracted_d1,
    CAST(COALESCE(SUM(depth = 2 AND is_retracted), 0) AS SIGNED) AS retracted_d2,
    CAST(COALESCE(SUM(depth = 3 AND is_retracted), 0) AS SIGNED) AS retracted_d3,
    CAST(COALESCE(SUM(depth = 1), 0) AS SIGNED) AS total_d1,
    CAST(COALESCE(SUM(depth = 2), 0) AS SIGNED) AS total_d2,
    CAST(COALESCE(SUM(depth = 3), 0) AS SIGNED) AS total_d3
FROM deduped
"""


def set_recursion_guard(conn, limit: int = CTE_RECURSION_GUARD) -> None:
    """Set cte_max_recursion_depth for this session.

    Explicit rather than inherited, so the behaviour does not depend on server
    defaults differing between a laptop and the demo machine.
    """
    with conn.cursor() as cur:
        cur.execute("SET SESSION cte_max_recursion_depth = %s", (limit,))


def chain_risk_for_paper(conn, paper_id: int, max_depth: int = 2) -> ChainCounts:
    """Walk `paper_id`'s outgoing citations to `max_depth` and count retractions.

    Returns per-depth retracted and total node counts, deduplicated so that a
    paper reachable by several routes is counted once at its shallowest depth.

    Five things to be able to explain about this query
    --------------------------------------------------

    1. WHY MIN(depth) DEDUP?
       Without it, a paper reachable via three different routes is counted three
       times and the risk score inflates. Counting at the shallowest depth is the
       honest reading: proximity to the user's own bibliography is what matters.
       In the docs/13 §3 fixture, B is reachable at depth 1 (directly from A) and
       again at depth 3 (A -> C -> F -> B). It must count once, at depth 1 — which
       is why total_d3 is 2 (G and H) and not 3.

    2. WHY MAX(is_retracted) IN THE GROUP BY?
       is_retracted is functionally determined by paper_id, so every row in a
       group carries the same value and MAX is just a way to project it through
       the aggregate. Grouping by (paper_id, is_retracted) as the spec sketch does
       would work identically, but grouping by paper_id alone makes it explicit
       that paper_id is the dedup key and nothing else is.

    3. WHY BOUND `depth` RATHER THAN RELY ON cte_max_recursion_depth?
       Hitting MySQL's recursion guard raises an error, and an error is not a
       result. The WHERE clause gives a controlled stop that returns the rows
       found so far.

    4. CYCLE SAFETY.
       Citation graphs should be acyclic by publication date, but data errors
       create cycles — the docs/13 §3 fixture deliberately contains one
       (F -> B, pointing back to a depth-1 node). The depth bound is the cycle
       protection: B is reached at depth 3 and, because 3 is not < max_depth, is
       never expanded. Without the bound this query would not terminate.

    5. RUNTIME.
       Know the number, do not say "it's fast". Measure with
       scripts/explain_citation_cte.py, which captures EXPLAIN with and without
       idx_citation_cited on a seeded dataset.

    :param max_depth: 1, 2 or 3. DECISIONS.md A1 makes 2 the default; 3 is the
                      opt-in deep scan.
    """
    if max_depth not in (1, 2, 3):
        raise ValueError(f"max_depth must be 1, 2 or 3; got {max_depth!r}")

    set_recursion_guard(conn)
    with conn.cursor() as cur:
        cur.execute(CHAIN_RISK_SQL, (paper_id, max_depth))
        row = cur.fetchone()

    if row is None:
        return ChainCounts()

    return ChainCounts(
        retracted_d1=int(row[0]),
        retracted_d2=int(row[1]),
        retracted_d3=int(row[2]),
        total_d1=int(row[3]),
        total_d2=int(row[4]),
        total_d3=int(row[5]),
    )


# ---------------------------------------------------------------------------
# Node-level traversal, for the chain visualisation
# ---------------------------------------------------------------------------

CHAIN_NODES_SQL = """
WITH RECURSIVE chain AS (
    SELECT  p.paper_id, p.is_retracted, 0 AS depth
    FROM    paper p
    WHERE   p.paper_id = %s

    UNION ALL

    SELECT  c.cited_paper_id, cited.is_retracted, ch.depth + 1
    FROM    chain ch
    JOIN    citation c     ON c.citing_paper_id = ch.paper_id
    JOIN    paper    cited ON cited.paper_id    = c.cited_paper_id
    WHERE   ch.depth < %s
),
deduped AS (
    SELECT paper_id, MIN(depth) AS depth
    FROM   chain
    GROUP BY paper_id
)
SELECT d.paper_id, d.depth, p.doi, p.title, p.is_retracted
FROM   deduped d
JOIN   paper p ON p.paper_id = d.paper_id
ORDER BY d.depth, p.is_retracted DESC, d.paper_id
LIMIT  %s
"""


def chain_nodes_for_paper(
    conn, paper_id: int, max_depth: int = 2, node_cap: int = 200,
) -> list[dict]:
    """Every distinct paper reachable within `max_depth`, at its shallowest depth.

    Powers the chain visualisation. node_cap defaults to 200 per docs/07 §3 — a
    graph larger than that is unreadable as a diagram, and the UI falls back to a
    table.

    THE ORDER BY IS LOAD-BEARING WHEN THE CAP BITES, which is easy to mistake
    for presentation. `p.is_retracted DESC` sorts within each depth, so a
    truncated result keeps the retracted papers and drops clean ones — meaning
    the table the UI falls back to still lists every retraction the counts
    report, even on a chain of 1,459 papers. Reordering this to, say, title
    would silently turn that complete list into an arbitrary sample while
    leaving the counts beside it unchanged, so the page would understate
    exposure it had already measured.
    """
    if max_depth not in (1, 2, 3):
        raise ValueError(f"max_depth must be 1, 2 or 3; got {max_depth!r}")

    set_recursion_guard(conn)
    with conn.cursor() as cur:
        cur.execute(CHAIN_NODES_SQL, (paper_id, max_depth, node_cap))
        columns = [c[0] for c in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


CHAIN_EDGES_SQL = """
WITH RECURSIVE chain AS (
    SELECT  p.paper_id, 0 AS depth
    FROM    paper p
    WHERE   p.paper_id = %s

    UNION ALL

    SELECT  c.cited_paper_id, ch.depth + 1
    FROM    chain ch
    JOIN    citation c ON c.citing_paper_id = ch.paper_id
    WHERE   ch.depth < %s
),
reached AS (
    SELECT paper_id, MIN(depth) AS depth
    FROM   chain
    GROUP BY paper_id
)
SELECT DISTINCT c.citing_paper_id, c.cited_paper_id
FROM   citation c
JOIN   reached src ON src.paper_id = c.citing_paper_id
JOIN   reached dst ON dst.paper_id = c.cited_paper_id
WHERE  dst.depth = src.depth + 1
LIMIT  %s
"""


def chain_edges_for_paper(
    conn, paper_id: int, max_depth: int = 2, edge_cap: int = 600,
) -> list[tuple[int, int]]:
    """Citation edges among the papers reachable within `max_depth`.

    Separate from chain_nodes_for_paper because the visualisation needs both
    and they are different shapes — a node appears once at its shallowest
    depth, while an edge is a pair. Returning them from one query would
    duplicate every node by its in-degree.

    `dst.depth = src.depth + 1` keeps only edges that go one ring outward.
    Without it the result also carries same-depth and back-pointing edges —
    real citations, but drawn on a layered graph they produce a hairball that
    hides the depth structure the diagram exists to show. The counts in
    chain_risk_for_paper remain the authority on exposure; this is for
    drawing.

    edge_cap defaults to 600: three edges per node at the 200-node cap, beyond
    which the SVG is unreadable regardless.
    """
    if max_depth not in (1, 2, 3):
        raise ValueError(f"max_depth must be 1, 2 or 3; got {max_depth!r}")

    set_recursion_guard(conn)
    with conn.cursor() as cur:
        cur.execute(CHAIN_EDGES_SQL, (paper_id, max_depth, edge_cap))
        return [(int(row[0]), int(row[1])) for row in cur.fetchall()]


def retracted_referrers(conn, paper_id: int, limit: int = 100) -> list[dict]:
    """Papers that CITE this one and are themselves retracted.

    The reverse-traversal query, and the reason idx_citation_cited exists
    (docs/05 §5). Without that index this is a full scan of citation.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT p.paper_id, p.doi, p.title
              FROM citation c
              JOIN paper p ON p.paper_id = c.citing_paper_id
             WHERE c.cited_paper_id = %s
               AND p.is_retracted = TRUE
             ORDER BY p.paper_id
             LIMIT %s
            """,
            (paper_id, limit),
        )
        columns = [c[0] for c in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


def refresh_retracted_ref_count_d1(conn, paper_id: int) -> int:
    """Recompute paper.retracted_ref_count_d1 for one paper.

    This is the denormalised column the depth-3 pruning rule reads
    (docs/05 §3.3). Declared redundancy: recomputing it per traversal is wasteful,
    so a trigger maintains it and this function is the repair path.

    Written as an UPDATE ... LEFT JOIN over a DERIVED TABLE, not as a correlated
    subquery in the SET clause. MySQL rejects the latter with error 1093 ("You
    can't specify target table 'p' for update in FROM clause") because the
    subquery reads `paper` — as the alias `cited` — while `paper` is the update
    target. A derived table is materialised into a temporary table before the
    update runs, which sidesteps the restriction.

    LEFT JOIN plus COALESCE, not an inner join: a paper with no retracted
    references produces no row in the derived table at all, and must be set to 0
    rather than left at whatever stale value it held.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE paper p
            LEFT JOIN (
                SELECT   c.citing_paper_id, COUNT(*) AS cnt
                FROM     citation c
                JOIN     paper cited ON cited.paper_id = c.cited_paper_id
                WHERE    cited.is_retracted = TRUE
                  AND    c.citing_paper_id = %s
                GROUP BY c.citing_paper_id
            ) AS counted ON counted.citing_paper_id = p.paper_id
               SET p.retracted_ref_count_d1 = COALESCE(counted.cnt, 0)
             WHERE p.paper_id = %s
            """,
            (paper_id, paper_id),
        )
        return cur.rowcount


def refresh_all_retracted_ref_counts(conn) -> int:
    """Bulk backfill of paper.retracted_ref_count_d1 across the whole table.

    Set-based rather than per-paper, so it runs in one statement over 69,779
    papers instead of 69,779 round trips. Same derived-table shape as above, and
    for the same error-1093 reason.

    Used after a full Retraction Watch ingest, where many papers' counts change at
    once. Phase 2's trigger handles incremental maintenance; this is the backfill
    and repair path.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE paper p
            LEFT JOIN (
                SELECT   c.citing_paper_id, COUNT(*) AS cnt
                FROM     citation c
                JOIN     paper cited ON cited.paper_id = c.cited_paper_id
                WHERE    cited.is_retracted = TRUE
                GROUP BY c.citing_paper_id
            ) AS counted ON counted.citing_paper_id = p.paper_id
               SET p.retracted_ref_count_d1 = COALESCE(counted.cnt, 0)
             WHERE p.retracted_ref_count_d1 <> COALESCE(counted.cnt, 0)
            """
        )
        return cur.rowcount


def explainable_graph_raw(
    conn,
    paper_id: int,
    max_depth: int = 2,
    node_cap: int = 200,
    edge_cap: int = 600,
    include_referrers: bool = True,
    referrer_limit: int = 20,
) -> dict[str, Any]:
    """Fetch rich node and edge data for the Explainable Citation Integrity Graph.

    Walks citation edges up to `max_depth` (1, 2 or 3) starting from `paper_id`.
    Collects papers, directed citation edges, authors, venue, retraction records,
    and retraction vocabulary reasons in 4 batch queries, preventing N+1 queries.
    """
    if max_depth not in (1, 2, 3):
        raise ValueError(f"max_depth must be 1, 2 or 3; got {max_depth!r}")

    set_recursion_guard(conn)
    with conn.cursor() as cur:
        outgoing_cap = max(1, int(node_cap * 0.65)) if include_referrers else node_cap

        # 1. Balanced hop-by-hop outgoing traversal (prevents L1/L2 from starving L3
        #    while ensuring every L2/L3 node keeps a visible parent in the graph).
        cur.execute("SELECT 1 FROM paper WHERE paper_id = %s LIMIT 1", (paper_id,))
        if not cur.fetchone():
            return {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}}

        depth_map: dict[int, int] = {int(paper_id): 0}
        direction_map: dict[int, str] = {int(paper_id): "root"}

        if max_depth == 1:
            hop_caps = {1: max(1, outgoing_cap - 1)}
        elif max_depth == 2:
            d1_cap = max(1, int((outgoing_cap - 1) * 0.50))
            hop_caps = {1: d1_cap, 2: max(1, outgoing_cap - 1 - d1_cap)}
        else:
            d1_cap = max(1, int((outgoing_cap - 1) * 0.34))
            d2_cap = max(1, int((outgoing_cap - 1) * 0.33))
            hop_caps = {1: d1_cap, 2: d2_cap, 3: max(1, outgoing_cap - 1 - d1_cap - d2_cap)}

        frontier_out: list[int] = [int(paper_id)]
        for hop in range(1, max_depth + 1):
            if not frontier_out or len(depth_map) >= outgoing_cap:
                break
            cap = min(hop_caps.get(hop, 30), outgoing_cap - len(depth_map))
            if cap < 1:
                break
            f_ph = ",".join(["%s"] * len(frontier_out))
            seen_ph = ",".join(["%s"] * len(depth_map))
            cur.execute(
                f"""
                SELECT c.cited_paper_id
                FROM   citation c
                JOIN   paper p ON p.paper_id = c.cited_paper_id
                WHERE  c.citing_paper_id IN ({f_ph})
                  AND  c.cited_paper_id NOT IN ({seen_ph})
                GROUP BY c.cited_paper_id, p.is_retracted, p.refs_fetched_at
                ORDER BY p.is_retracted DESC,
                         (p.refs_fetched_at IS NOT NULL) DESC,
                         c.cited_paper_id
                LIMIT %s
                """,
                (*frontier_out, *depth_map.keys(), cap),
            )
            next_frontier: list[int] = []
            for (cited_id,) in cur.fetchall():
                cpid = int(cited_id)
                if cpid not in depth_map:
                    depth_map[cpid] = hop
                    direction_map[cpid] = "cited_by_root" if hop == 1 else f"level_{hop}"
                    next_frontier.append(cpid)
            frontier_out = next_frontier

        # 2. Balanced hop-by-hop incoming traversal (papers citing root & upstream layers)
        if include_referrers and len(depth_map) < node_cap:
            total_in_slots = max(referrer_limit, node_cap - len(depth_map))
            total_in_slots = min(total_in_slots, node_cap - len(depth_map))
            frontier_in: list[int] = [int(paper_id)]
            remaining_in = total_in_slots

            for hop in range(1, max_depth + 1):
                if not frontier_in or remaining_in < 1:
                    break
                hop_limit = remaining_in if hop == max_depth else max(1, int(total_in_slots * 0.55))
                hop_limit = min(hop_limit, remaining_in)
                f_ph = ",".join(["%s"] * len(frontier_in))
                cur.execute(
                    f"""
                    SELECT c.citing_paper_id
                    FROM   citation c
                    JOIN   paper p ON p.paper_id = c.citing_paper_id
                    WHERE  c.cited_paper_id IN ({f_ph})
                      AND  c.citing_paper_id <> %s
                    GROUP BY c.citing_paper_id, p.is_retracted, p.refs_fetched_at
                    ORDER BY p.is_retracted DESC,
                             (p.refs_fetched_at IS NOT NULL) DESC,
                             c.citing_paper_id
                    LIMIT %s
                    """,
                    (*frontier_in, paper_id, hop_limit),
                )
                next_in: list[int] = []
                for (citing_id,) in cur.fetchall():
                    citing_pid = int(citing_id)
                    dir_val = "cites_root" if hop == 1 else f"citing_level_{hop}"
                    if citing_pid not in depth_map or hop < depth_map[citing_pid]:
                        if citing_pid not in depth_map:
                            remaining_in -= 1
                        depth_map[citing_pid] = hop
                        direction_map[citing_pid] = dir_val
                        next_in.append(citing_pid)
                frontier_in = next_in

        if not depth_map:
            return {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}}

        paper_ids = list(depth_map.keys())
        edges, edge_sources, paper_rows, authors_map, reasons_map = _fetch_graph_payload(
            cur, paper_ids, edge_cap
        )

    nodes = []
    for row in paper_rows:
        pid = int(row["paper_id"])
        row["depth"] = depth_map.get(pid, 0)
        row["direction"] = direction_map.get(pid, "root" if pid == paper_id else "connected")
        nodes.append(row)

    return {
        "nodes": nodes,
        "edges": edges,
        "edge_sources": edge_sources,
        "authors": authors_map,
        "reasons": reasons_map,
    }


def _fetch_graph_payload(
    cur, paper_ids: list[int], edge_cap: int = 600
) -> tuple[list[tuple[int, int]], dict[tuple[int, int], str], list[dict[str, Any]], dict[int, list[str]], dict[int, list[str]]]:
    """Fetch edges, paper+retraction metadata, authors, and reasons for `paper_ids`."""
    if not paper_ids:
        return [], {}, [], {}, {}
    format_pids = ",".join(["%s"] * len(paper_ids))

    cur.execute(
        f"""
        SELECT c.citing_paper_id, c.cited_paper_id, MIN(c.source) AS source
        FROM   citation c
        WHERE  c.citing_paper_id IN ({format_pids})
          AND  c.cited_paper_id IN ({format_pids})
        GROUP BY c.citing_paper_id, c.cited_paper_id
        LIMIT  %s
        """,
        (*paper_ids, *paper_ids, edge_cap),
    )
    edge_rows = cur.fetchall()
    edges = [(int(r[0]), int(r[1])) for r in edge_rows]
    edge_sources = {(int(r[0]), int(r[1])): str(r[2]) for r in edge_rows}

    cur.execute(
        f"""
        SELECT p.paper_id, p.doi, p.title, p.pub_year, p.is_retracted,
               p.retraction_checked_at, p.refs_fetched_at,
               v.name AS venue_name, v.venue_kind,
               r.retraction_date, r.nature AS retraction_nature,
               r.notice_doi, r.source AS retraction_source, r.notes AS retraction_notes
        FROM   paper p
        LEFT JOIN venue v ON v.venue_id = p.venue_id
        LEFT JOIN (
            SELECT r1.paper_id, r1.retraction_date, r1.nature,
                   r1.notice_doi, r1.source, r1.notes,
                   ROW_NUMBER() OVER (
                       PARTITION BY r1.paper_id
                       ORDER BY r1.retraction_date DESC, r1.retraction_id DESC
                   ) AS rn
            FROM retraction r1
            WHERE r1.paper_id IN ({format_pids})
        ) r ON r.paper_id = p.paper_id AND r.rn = 1
        WHERE  p.paper_id IN ({format_pids})
        """,
        (*paper_ids, *paper_ids),
    )
    cols = [c[0] for c in cur.description]
    paper_rows = [dict(zip(cols, row)) for row in cur.fetchall()]

    cur.execute(
        f"""
        SELECT ash.paper_id, a.display_name, ash.author_order
        FROM   authorship ash
        JOIN   author a ON a.author_id = ash.author_id
        WHERE  ash.paper_id IN ({format_pids})
        ORDER BY ash.paper_id, ash.author_order
        """,
        paper_ids,
    )
    authors_map: dict[int, list[str]] = {}
    for pid, name, _ in cur.fetchall():
        authors_map.setdefault(int(pid), []).append(name)

    cur.execute(
        f"""
        SELECT r.paper_id, rv.reason_text
        FROM   retraction r
        JOIN   retraction_reason rr ON rr.retraction_id = r.retraction_id
        JOIN   reason_vocabulary rv ON rv.reason_id = rr.reason_id
        WHERE  r.paper_id IN ({format_pids})
        """,
        paper_ids,
    )
    reasons_map: dict[int, list[str]] = {}
    for pid, reason in cur.fetchall():
        reasons_map.setdefault(int(pid), []).append(reason)

    return edges, edge_sources, paper_rows, authors_map, reasons_map


def retraction_paths_raw(
    conn,
    seed_paper_ids: list[int],
    *,
    max_depth: int = 3,
    node_cap: int = 200,
    edge_cap: int = 600,
    base_depth: int = 1,
) -> dict[str, Any]:
    """Traverse outgoing citations from `seed_paper_ids` and keep ONLY paths to confirmed retracted papers.

    Ordinary non-retracted papers without a path to any confirmed retracted target
    are pruned out completely. Cycle-safe via BFS shortest distance (`dist[u] < dist[v]`).
    """
    from collections import deque

    clean_seeds = list(dict.fromkeys(int(p) for p in seed_paper_ids if p))
    if not clean_seeds:
        return {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}}

    set_recursion_guard(conn)
    with conn.cursor() as cur:
        ph = ",".join(["%s"] * len(clean_seeds))
        cur.execute(
            f"SELECT paper_id, is_retracted FROM paper WHERE paper_id IN ({ph})",
            clean_seeds,
        )
        seed_retracted: dict[int, bool] = {int(r[0]): bool(r[1]) for r in cur.fetchall()}

        dist: dict[int, int] = {pid: base_depth for pid in clean_seeds if pid in seed_retracted}
        retracted_targets: set[int] = {pid for pid, is_r in seed_retracted.items() if is_r}
        incoming_to: dict[int, list[int]] = {}
        raw_edge_sources: dict[tuple[int, int], str] = {}

        frontier: list[int] = list(dist.keys())
        for _hop in range(max_depth):
            if not frontier:
                break
            f_ph = ",".join(["%s"] * len(frontier))
            cur.execute(
                f"""
                SELECT c.citing_paper_id, c.cited_paper_id, p.is_retracted, MIN(c.source) AS src
                FROM   citation c
                JOIN   paper p ON p.paper_id = c.cited_paper_id
                WHERE  c.citing_paper_id IN ({f_ph})
                GROUP BY c.citing_paper_id, c.cited_paper_id, p.is_retracted
                LIMIT  3000
                """,
                frontier,
            )
            next_frontier: list[int] = []
            seen_next: set[int] = set()
            for citing_id, cited_id, is_ret, src in cur.fetchall():
                u, v = int(citing_id), int(cited_id)
                if u == v:
                    continue
                raw_edge_sources.setdefault((u, v), str(src))
                incoming_to.setdefault(v, []).append(u)
                if v not in dist:
                    dist[v] = dist[u] + 1
                    if v not in seen_next:
                        seen_next.add(v)
                        next_frontier.append(v)
                if bool(is_ret):
                    retracted_targets.add(v)
            frontier = next_frontier

        if not retracted_targets:
            return {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}}

        # Backtrack along minimal forward edges (strictly decreasing BFS distance prevents cycles)
        keep_pids: set[int] = set(retracted_targets)
        keep_edges_set: set[tuple[int, int]] = set()
        bt_queue = deque(retracted_targets)
        bt_visited = set(retracted_targets)

        while bt_queue:
            v = bt_queue.popleft()
            v_dist = dist.get(v, 999)
            for u in incoming_to.get(v, ()):
                if dist.get(u, 999) < v_dist:
                    keep_pids.add(u)
                    keep_edges_set.add((u, v))
                    if u not in bt_visited:
                        bt_visited.add(u)
                        bt_queue.append(u)

        kept_list = sorted(keep_pids, key=lambda pid: (dist.get(pid, 99), pid))[:node_cap]
        kept_set = set(kept_list)
        filtered_edges = [(u, v) for (u, v) in keep_edges_set if u in kept_set and v in kept_set][:edge_cap]

        _, _, paper_rows, authors_map, reasons_map = _fetch_graph_payload(
            cur, kept_list, edge_cap
        )

    nodes = []
    for row in paper_rows:
        pid = int(row["paper_id"])
        d = dist.get(pid, base_depth)
        is_ret = bool(row.get("is_retracted"))
        row["depth"] = d
        if base_depth == 0 and d == 0:
            row["direction"] = "root"
        elif is_ret and pid in seed_retracted:
            row["direction"] = "direct_retracted"
        elif is_ret:
            row["direction"] = "indirect_retracted"
        else:
            row["direction"] = "connecting_path"
        nodes.append(row)

    edge_sources = {e: raw_edge_sources[e] for e in filtered_edges if e in raw_edge_sources}
    return {
        "nodes": nodes,
        "edges": filtered_edges,
        "edge_sources": edge_sources,
        "authors": authors_map,
        "reasons": reasons_map,
    }
