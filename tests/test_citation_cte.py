"""Tests for the recursive CTE — the project's flagship graded artefact.

docs/13 §3 is blunt about why this file matters: "If this test passes, you
understand your own query. If you can't write this fixture, you don't yet — and
the viva will find out."

Every expected number below was computed BY HAND from the graph in
tests/conftest.py (GRAPH_NODES / GRAPH_EDGES), not read off a previous run. The
derivation is in tests/fixtures/eight_node_graph.sql.
"""

from __future__ import annotations

import pytest

from app.repositories.citation_repo import (
    CHAIN_RISK_NORMALISER,
    DEPTH_WEIGHTS,
    ChainCounts,
    chain_nodes_for_paper,
    chain_risk_for_paper,
    refresh_all_retracted_ref_counts,
    refresh_retracted_ref_count_d1,
    retracted_referrers,
)


# ===========================================================================
# THE headline test — exact hand-computed numbers for node A at depth 3
# ===========================================================================

class TestHandComputedExpectations:
    """docs/13 §3's table, asserted exactly."""

    def test_node_a_at_depth_3_matches_hand_computation(self, db, eight_node_graph):
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=3)

        # depth 1: {B, C, D} — C retracted
        assert counts.total_d1 == 3
        assert counts.retracted_d1 == 1

        # depth 2: {E, F} — F retracted
        assert counts.total_d2 == 2
        assert counts.retracted_d2 == 1

        # depth 3: {G, H} — G retracted.
        # NOT {G, H, B}: B was already seen at depth 1 and the MIN(depth) dedup
        # counts it once, at its shallowest depth.
        assert counts.total_d3 == 2
        assert counts.retracted_d3 == 1

    def test_chain_risk_raw_is_exactly_1_55(self, db, eight_node_graph):
        """1.00(1) + 0.40(1) + 0.15(1) = 1.55 — docs/13 §3."""
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=3)
        assert counts.chain_risk_raw == pytest.approx(1.55)

    def test_chain_risk_normalised_divides_by_three(self, db, eight_node_graph):
        """DECISIONS.md A5 normalises by 3.0."""
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=3)
        assert counts.chain_risk_normalised == pytest.approx(1.55 / 3.0)


# ===========================================================================
# The dedup rule — the single most important behaviour in the query
# ===========================================================================

class TestShallowestDepthDedup:
    def test_b_is_counted_at_depth_1_not_depth_3(self, db, eight_node_graph):
        """B is reachable directly (depth 1) and via A->C->F->B (depth 3).

        Without MIN(depth) dedup, B would be counted twice and the totals would
        be 3/2/3 instead of 3/2/2 — inflating the risk score.
        """
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=3)
        assert counts.total_d3 == 2, (
            "B leaked into depth 3 — the MIN(depth) dedup is not working"
        )

    def test_node_b_appears_exactly_once_across_all_depths(self, db, eight_node_graph):
        """Node-level view: B must appear on exactly one row, at depth 1."""
        nodes = chain_nodes_for_paper(db, eight_node_graph["A"], max_depth=3)
        b_rows = [n for n in nodes if n["paper_id"] == eight_node_graph["B"]]
        assert len(b_rows) == 1, f"B appeared {len(b_rows)} times, expected once"
        assert b_rows[0]["depth"] == 1, "B should be recorded at its shallowest depth"

    def test_total_distinct_nodes_is_eight(self, db, eight_node_graph):
        """All 8 nodes reachable from A, each exactly once (A itself at depth 0)."""
        nodes = chain_nodes_for_paper(db, eight_node_graph["A"], max_depth=3)
        assert len(nodes) == 8
        assert len({n["paper_id"] for n in nodes}) == 8

    def test_sum_of_totals_equals_distinct_nodes_excluding_anchor(
        self, db, eight_node_graph
    ):
        """Internal consistency: the per-depth counts must partition the node set.

        7 nodes excluding A itself = total_d1 + total_d2 + total_d3.
        """
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=3)
        assert counts.total_d1 + counts.total_d2 + counts.total_d3 == 7


# ===========================================================================
# Cycle safety
# ===========================================================================

class TestCycleSafety:
    def test_query_terminates_despite_the_f_to_b_cycle(self, db, eight_node_graph):
        """F -> B points back to a depth-1 node. The depth bound is what stops
        the recursion; without it this query would not terminate."""
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=3)
        assert counts.total_d1 == 3  # completed, did not hang or error

    def test_starting_from_inside_the_cycle_also_terminates(self, db, eight_node_graph):
        """C -> F -> B -> E -> G,H. Walking from C enters the cycle immediately."""
        counts = chain_risk_for_paper(db, eight_node_graph["C"], max_depth=3)
        # depth 1: {F} retracted
        assert counts.total_d1 == 1
        assert counts.retracted_d1 == 1
        # depth 2: {B} clean
        assert counts.total_d2 == 1
        assert counts.retracted_d2 == 0
        # depth 3: {E} clean
        assert counts.total_d3 == 1
        assert counts.retracted_d3 == 0


# ===========================================================================
# Depth bounding
# ===========================================================================

class TestDepthBound:
    def test_depth_1_stops_after_one_hop(self, db, eight_node_graph):
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=1)
        assert (counts.total_d1, counts.retracted_d1) == (3, 1)
        assert (counts.total_d2, counts.retracted_d2) == (0, 0)
        assert (counts.total_d3, counts.retracted_d3) == (0, 0)

    def test_depth_2_is_the_default(self, db, eight_node_graph):
        """DECISIONS.md A1 makes depth 2 the default."""
        explicit = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=2)
        default = chain_risk_for_paper(db, eight_node_graph["A"])
        assert explicit == default

    def test_depth_2_reaches_e_and_f_but_not_g_and_h(self, db, eight_node_graph):
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=2)
        assert (counts.total_d1, counts.retracted_d1) == (3, 1)
        assert (counts.total_d2, counts.retracted_d2) == (2, 1)
        assert (counts.total_d3, counts.retracted_d3) == (0, 0)

    def test_depth_2_risk_excludes_the_depth_3_retraction(self, db, eight_node_graph):
        """1.00(1) + 0.40(1) = 1.40, without G's 0.15 contribution."""
        counts = chain_risk_for_paper(db, eight_node_graph["A"], max_depth=2)
        assert counts.chain_risk_raw == pytest.approx(1.40)

    @pytest.mark.parametrize("bad_depth", [0, 4, -1, 10, 100])
    def test_out_of_range_depth_is_rejected(self, db, eight_node_graph, bad_depth):
        """Only 1, 2, 3 are meaningful. DEEP_SCAN_MAX_DEPTH is 3."""
        with pytest.raises(ValueError, match="max_depth"):
            chain_risk_for_paper(db, eight_node_graph["A"], max_depth=bad_depth)


# ===========================================================================
# Leaf and empty cases — the 41%-zero-references problem
# ===========================================================================

class TestNoReferenceData:
    def test_leaf_node_returns_all_zeros(self, db, eight_node_graph):
        """D has no outgoing edges."""
        counts = chain_risk_for_paper(db, eight_node_graph["D"], max_depth=3)
        assert counts == ChainCounts()
        assert counts.chain_risk_raw == 0.0

    def test_leaf_node_reports_no_reference_data(self, db, eight_node_graph):
        """41% of real works have zero referenced_works
        (docs/design/data-inspection.md §10.1). 'No risky citations found' and
        'we hold no citation data' are different claims, and the UI must not
        present them identically."""
        counts = chain_risk_for_paper(db, eight_node_graph["D"], max_depth=3)
        assert counts.has_any_reference_data is False

    def test_node_with_clean_references_has_data_but_no_risk(self, db, eight_node_graph):
        """B -> E -> G,H. Edges exist, so we DO have data; G is retracted at d2."""
        counts = chain_risk_for_paper(db, eight_node_graph["B"], max_depth=3)
        assert counts.has_any_reference_data is True
        assert counts.total_d1 == 1          # {E}
        assert counts.retracted_d1 == 0
        assert counts.total_d2 == 2          # {G, H}
        assert counts.retracted_d2 == 1      # G

    def test_nonexistent_paper_returns_zeros(self, db):
        counts = chain_risk_for_paper(db, 999_999_999, max_depth=3)
        assert counts == ChainCounts()
        assert counts.has_any_reference_data is False


# ===========================================================================
# Node-level traversal, for the chain visualisation
# ===========================================================================

class TestChainNodes:
    def test_depths_are_assigned_correctly(self, db, eight_node_graph):
        nodes = chain_nodes_for_paper(db, eight_node_graph["A"], max_depth=3)
        by_id = {n["paper_id"]: n["depth"] for n in nodes}
        g = eight_node_graph

        assert by_id[g["A"]] == 0
        assert by_id[g["B"]] == 1   # shallowest, despite also being at depth 3
        assert by_id[g["C"]] == 1
        assert by_id[g["D"]] == 1
        assert by_id[g["E"]] == 2
        assert by_id[g["F"]] == 2
        assert by_id[g["G"]] == 3
        assert by_id[g["H"]] == 3

    def test_retracted_nodes_are_identified(self, db, eight_node_graph):
        nodes = chain_nodes_for_paper(db, eight_node_graph["A"], max_depth=3)
        retracted = {n["paper_id"] for n in nodes if n["is_retracted"]}
        g = eight_node_graph
        assert retracted == {g["C"], g["F"], g["G"]}

    def test_node_cap_is_enforced(self, db, eight_node_graph):
        """docs/07 §3 caps the visualisation at 200 nodes; beyond that the UI
        falls back to a table."""
        nodes = chain_nodes_for_paper(db, eight_node_graph["A"], max_depth=3, node_cap=3)
        assert len(nodes) == 3

    @pytest.mark.parametrize("bad_depth", [0, 4, -1])
    def test_out_of_range_depth_is_rejected(self, db, eight_node_graph, bad_depth):
        with pytest.raises(ValueError, match="max_depth"):
            chain_nodes_for_paper(db, eight_node_graph["A"], max_depth=bad_depth)


# ===========================================================================
# Reverse traversal — why idx_citation_cited exists
# ===========================================================================

class TestReverseTraversal:
    def test_finds_retracted_papers_that_cite_this_one(self, db, eight_node_graph):
        """B is cited by A (clean) and F (RETRACTED). Only F should come back."""
        referrers = retracted_referrers(db, eight_node_graph["B"])
        ids = {r["paper_id"] for r in referrers}
        assert ids == {eight_node_graph["F"]}

    def test_returns_empty_when_no_retracted_citers(self, db, eight_node_graph):
        """H is cited only by E, which is clean."""
        assert retracted_referrers(db, eight_node_graph["H"]) == []

    def test_respects_the_limit(self, db, eight_node_graph):
        assert len(retracted_referrers(db, eight_node_graph["B"], limit=0)) == 0


# ===========================================================================
# The denormalised pruning-rule column
# ===========================================================================

class TestRetractedRefCountD1:
    def test_counts_only_direct_retracted_references(self, db, eight_node_graph):
        """A -> B, C, D. Only C is retracted, so the count is 1."""
        refresh_retracted_ref_count_d1(db, eight_node_graph["A"])
        with db.cursor() as cur:
            cur.execute(
                "SELECT retracted_ref_count_d1 FROM paper WHERE paper_id = %s",
                (eight_node_graph["A"],),
            )
            assert cur.fetchone()[0] == 1

    def test_does_not_count_deeper_retractions(self, db, eight_node_graph):
        """B -> E only. E is clean; G (retracted) is two hops away and must not
        be counted in a DEPTH-1 counter."""
        refresh_retracted_ref_count_d1(db, eight_node_graph["B"])
        with db.cursor() as cur:
            cur.execute(
                "SELECT retracted_ref_count_d1 FROM paper WHERE paper_id = %s",
                (eight_node_graph["B"],),
            )
            assert cur.fetchone()[0] == 0

    def test_leaf_node_counts_zero(self, db, eight_node_graph):
        refresh_retracted_ref_count_d1(db, eight_node_graph["D"])
        with db.cursor() as cur:
            cur.execute(
                "SELECT retracted_ref_count_d1 FROM paper WHERE paper_id = %s",
                (eight_node_graph["D"],),
            )
            assert cur.fetchone()[0] == 0

    def test_retracted_parent_with_retracted_child(self, db, eight_node_graph):
        """C is retracted AND cites F which is retracted. Count is 1."""
        refresh_retracted_ref_count_d1(db, eight_node_graph["C"])
        with db.cursor() as cur:
            cur.execute(
                "SELECT retracted_ref_count_d1 FROM paper WHERE paper_id = %s",
                (eight_node_graph["C"],),
            )
            assert cur.fetchone()[0] == 1

    def test_stale_nonzero_count_is_reset_to_zero(self, db, eight_node_graph):
        """LEFT JOIN + COALESCE matters here.

        A paper with no retracted references produces NO row in the derived table.
        With an inner join it would keep whatever stale value it held; with
        LEFT JOIN + COALESCE it is correctly set to 0.
        """
        with db.cursor() as cur:
            cur.execute(
                "UPDATE paper SET retracted_ref_count_d1 = 99 WHERE paper_id = %s",
                (eight_node_graph["D"],),
            )
        refresh_retracted_ref_count_d1(db, eight_node_graph["D"])
        with db.cursor() as cur:
            cur.execute(
                "SELECT retracted_ref_count_d1 FROM paper WHERE paper_id = %s",
                (eight_node_graph["D"],),
            )
            assert cur.fetchone()[0] == 0, "stale count was not reset"

    def test_bulk_refresh_fixes_several_papers_at_once(self, db, eight_node_graph):
        """The set-based backfill, used after a full Retraction Watch ingest."""
        g = eight_node_graph
        with db.cursor() as cur:
            cur.executemany(
                "UPDATE paper SET retracted_ref_count_d1 = 42 WHERE paper_id = %s",
                [(g["A"],), (g["B"],), (g["C"],), (g["D"],)],
            )

        refresh_all_retracted_ref_counts(db)

        with db.cursor() as cur:
            cur.execute(
                "SELECT paper_id, retracted_ref_count_d1 FROM paper "
                "WHERE paper_id IN (%s, %s, %s, %s)",
                (g["A"], g["B"], g["C"], g["D"]),
            )
            actual = dict(cur.fetchall())

        assert actual[g["A"]] == 1   # cites C (retracted)
        assert actual[g["B"]] == 0   # cites E only, which is clean
        assert actual[g["C"]] == 1   # cites F (retracted)
        assert actual[g["D"]] == 0   # leaf, no outgoing edges


# ===========================================================================
# Pure-Python scoring arithmetic (no database)
# ===========================================================================

class TestChainCountsArithmetic:
    def test_weights_match_decisions_md(self):
        """DECISIONS.md A5: d1 = 1.00, d2 = 0.40, d3 = 0.15."""
        assert DEPTH_WEIGHTS == {1: 1.00, 2: 0.40, 3: 0.15}
        assert CHAIN_RISK_NORMALISER == 3.0

    def test_empty_counts_score_zero(self):
        assert ChainCounts().chain_risk_raw == 0.0
        assert ChainCounts().has_any_reference_data is False

    @pytest.mark.parametrize(
        "d1,d2,d3,expected",
        [
            (1, 0, 0, 1.00),
            (0, 1, 0, 0.40),
            (0, 0, 1, 0.15),
            (1, 1, 1, 1.55),   # the docs/13 §3 fixture
            (2, 0, 0, 2.00),
            (3, 2, 1, 3.95),   # 3.00 + 0.80 + 0.15
            (0, 0, 0, 0.00),
        ],
    )
    def test_weighted_sum(self, d1, d2, d3, expected):
        counts = ChainCounts(
            retracted_d1=d1, retracted_d2=d2, retracted_d3=d3,
            total_d1=d1, total_d2=d2, total_d3=d3,
        )
        assert counts.chain_risk_raw == pytest.approx(expected)

    def test_depth_1_retraction_outweighs_depth_3(self):
        """Geometric decay: proximity to the user's own bibliography matters."""
        near = ChainCounts(retracted_d1=1, total_d1=1)
        far = ChainCounts(retracted_d3=1, total_d3=1)
        assert near.chain_risk_raw > far.chain_risk_raw

    def test_one_near_retraction_outweighs_six_distant_ones(self):
        """1.00 > 6 x 0.15 = 0.90 — a deliberate consequence of the weights, and
        the kind of thing to be ready to justify in a viva."""
        near = ChainCounts(retracted_d1=1, total_d1=1)
        far = ChainCounts(retracted_d3=6, total_d3=6)
        assert near.chain_risk_raw > far.chain_risk_raw

    def test_has_data_is_true_when_totals_exist_without_retractions(self):
        counts = ChainCounts(total_d1=5)
        assert counts.has_any_reference_data is True
        assert counts.chain_risk_raw == 0.0
