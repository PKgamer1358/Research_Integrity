"""Tests for the citation-chain visualisation (docs/08 §6.6).

Two kinds of thing are asserted here, and the second matters more.

The geometry tests check that nodes land inside the canvas, on their own ring,
and shrink when a ring is crowded. Those are ordinary correctness.

The rest check that the diagram does not CLAIM more than it knows: that a
chain too large to draw falls back to a table rather than a misleading
subset, that "no retracted citations" stays distinguishable from "we hold no
citation data", and that a book with no matched paper is not described as a
paper whose data is missing. A diagram is read faster and trusted more than
prose, so an honest-looking wrong one does more damage than a blank space.
"""

from __future__ import annotations

import math

import pytest

from app.integrity.scoring import CHAIN_RISK, CLEAN, NOT_APPLICABLE, UNVERIFIABLE
from app.services import chain_service as cs
from app.services.report_service import DepthBar, ReportItemView, ReportView
from app.web.verdicts import presentation


def _item(seq=1, verdict=CHAIN_RISK, *, paper_id=1, bars=((1, 0, 0), (2, 0, 0)),
          refs_data=True, **kwargs) -> ReportItemView:
    look = presentation(verdict)
    depth_bars = [DepthBar(d, r, t) for d, r, t in bars]
    return ReportItemView(
        seq=seq, verdict=verdict, headline=look.headline, label=look.label,
        icon=look.icon, css_key=verdict.lower(),
        raw_reference=f"Author A. Reference {seq}. Journal. 2019.",
        paper_id=paper_id, depth_bars=depth_bars,
        chain_retracted_total=sum(r for _, r, _ in bars),
        chain_nodes_total=sum(t for _, _, t in bars),
        refs_data_available=refs_data, **kwargs,
    )


def _report(items, **kwargs) -> ReportView:
    from datetime import datetime

    defaults = dict(
        report_id=1, public_id="R0CHAINTESTCHAINTESTCHAIN",
        score=25, band="MODERATE", band_css="moderate",
        created_at=datetime(2026, 10, 1), max_depth_used=2, nodes_visited=0,
        method_version="v1", is_partial=False, needs_recompute=False,
        reference_count=len(items), counts={}, items=items,
    )
    defaults.update(kwargs)
    return ReportView(**defaults)


class _FakeCitationRepo:
    """Stands in for citation_repo so layout can be tested without a graph."""

    def __init__(self, nodes, edges):
        self._nodes = nodes
        self._edges = edges
        self.node_cap_seen = None

    def chain_nodes_for_paper(self, conn, paper_id, max_depth=2, node_cap=200):
        self.node_cap_seen = node_cap
        return list(self._nodes)[:node_cap]

    def chain_edges_for_paper(self, conn, paper_id, max_depth=2, edge_cap=600):
        return list(self._edges)[:edge_cap]


@pytest.fixture
def fake_repo(monkeypatch):
    def install(nodes, edges=()):
        repo = _FakeCitationRepo(nodes, edges)
        monkeypatch.setattr("app.repositories.citation_repo.chain_nodes_for_paper",
                            repo.chain_nodes_for_paper)
        monkeypatch.setattr("app.repositories.citation_repo.chain_edges_for_paper",
                            repo.chain_edges_for_paper)
        return repo
    return install


def _node(pid, depth, retracted=False, title=None):
    return {"paper_id": pid, "depth": depth, "doi": f"10.1/{pid}",
            "title": title or f"Paper {pid}", "is_retracted": retracted}


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------

class TestGeometry:
    def test_positions_sit_on_the_ring_radius(self, fake_repo):
        fake_repo([_node(1, 0), _node(2, 1), _node(3, 1), _node(4, 2)])
        view = cs.build_chain(None, _report([_item()]),
                              _item(bars=((1, 0, 2), (2, 0, 1))))
        for node in view.nodes:
            if node.depth == 0:
                continue
            distance = math.hypot(node.x - cs.CENTRE, node.y - cs.CENTRE)
            assert distance == pytest.approx(cs.RING_RADIUS[node.depth], abs=0.5)

    def test_every_node_lands_inside_the_canvas(self, fake_repo):
        fake_repo([_node(1, 0)] + [_node(i, 2) for i in range(2, 60)])
        view = cs.build_chain(None, _report([_item()]),
                              _item(bars=((1, 0, 0), (2, 0, 58))))
        for node in view.nodes:
            assert 0 <= node.x - node.r and node.x + node.r <= cs.CANVAS
            assert 0 <= node.y - node.r and node.y + node.r <= cs.CANVAS

    def test_the_centre_node_is_at_the_centre_and_larger(self, fake_repo):
        fake_repo([_node(1, 0), _node(2, 1)])
        view = cs.build_chain(None, _report([_item()]),
                              _item(bars=((1, 0, 1), (2, 0, 0))))
        centre = next(n for n in view.nodes if n.depth == 0)
        assert (centre.x, centre.y) == (cs.CENTRE, cs.CENTRE)
        assert centre.r > cs.NODE_RADIUS

    def test_the_first_node_on_a_ring_is_at_the_top(self, fake_repo):
        """Starting at the right edge reads as an arbitrary offset; the top
        reads as the beginning of a clock face."""
        fake_repo([_node(1, 0), _node(2, 1)])
        view = cs.build_chain(None, _report([_item()]),
                              _item(bars=((1, 0, 1), (2, 0, 0))))
        node = next(n for n in view.nodes if n.depth == 1)
        assert node.x == pytest.approx(cs.CENTRE, abs=0.5)
        assert node.y < cs.CENTRE

    def test_nodes_shrink_on_a_crowded_ring(self, fake_repo):
        """A few hundred papers at a fixed radius merge into a solid band,
        which reads as one enormous node rather than as many."""
        sparse = cs._ring_node_radius(6, cs.RING_RADIUS[1])
        crowded = cs._ring_node_radius(400, cs.RING_RADIUS[1])
        assert crowded < sparse
        assert crowded >= cs.MIN_NODE_RADIUS

    def test_node_radius_never_drops_below_the_visible_floor(self):
        assert cs._ring_node_radius(100_000, 50.0) == cs.MIN_NODE_RADIUS

    def test_node_radius_is_capped_on_a_near_empty_ring(self):
        assert cs._ring_node_radius(1, cs.RING_RADIUS[2]) == cs.NODE_RADIUS

    def test_positions_are_distinct(self, fake_repo):
        fake_repo([_node(1, 0)] + [_node(i, 1) for i in range(2, 20)])
        view = cs.build_chain(None, _report([_item()]),
                              _item(bars=((1, 0, 18), (2, 0, 0))))
        ring = [(round(n.x, 3), round(n.y, 3)) for n in view.nodes
                if n.depth == 1]
        assert len(set(ring)) == len(ring)


# ---------------------------------------------------------------------------
# The honesty properties
# ---------------------------------------------------------------------------

class TestRetractedAreNotClustered:
    def test_ring_order_is_independent_of_retraction_status(self, fake_repo):
        """chain_nodes_for_paper orders by (depth, is_retracted DESC), which
        is right for a list and wrong for a ring: placing nodes in that order
        seats every retracted paper shoulder-to-shoulder at the top, and a
        reader infers the retractions are related to each other. They are
        not — the adjacency is an artefact of a sort key.
        """
        # Arrives retracted-first, exactly as the SQL returns it, and with
        # the retracted ids scattered through the range rather than grouped —
        # which is how they sit in the real corpus.
        nodes = [_node(1, 0)]
        nodes += [_node(pid, 1, retracted=True) for pid in (4, 11, 17)]
        nodes += [_node(pid, 1) for pid in
                  (2, 3, 5, 6, 7, 8, 9, 10, 12, 13, 14, 15, 16, 18, 19)]
        fake_repo(nodes)

        view = cs.build_chain(None, _report([_item()]),
                              _item(bars=((1, 3, 18), (2, 0, 0))))

        def clockwise_from_top(node):
            """Placement starts at -90 degrees, so plain atan2 (which starts
            due left) returns a ROTATION of the ring rather than its order."""
            angle = math.atan2(node.y - cs.CENTRE, node.x - cs.CENTRE)
            return (angle + math.pi / 2.0) % (2.0 * math.pi)

        ring = sorted((n for n in view.nodes if n.depth == 1),
                      key=clockwise_from_top)

        # The invariant is that angular position is decided by paper_id, so
        # it carries no information about retraction status. Asserting
        # "never adjacent" would be wrong — three genuinely consecutive ids
        # SHOULD sit together — and would make the test depend on the
        # fixture's id choices rather than on the property.
        assert [n.paper_id for n in ring] == sorted(n.paper_id for n in ring)

        # Which, for ids scattered like the real ones, means the retracted
        # nodes are not the contiguous block the SQL order would have made.
        flags = [n.is_retracted for n in ring]
        retracted_at = [i for i, f in enumerate(flags) if f]
        assert len(retracted_at) == 3
        assert retracted_at != [0, 1, 2]

    def test_retracted_nodes_are_painted_last(self, fake_repo):
        """Paint order only — so a muted neighbour cannot occlude one."""
        nodes = [_node(1, 0)] + [_node(2, 1, retracted=True), _node(3, 1)]
        fake_repo(nodes)
        view = cs.build_chain(None, _report([_item()]),
                              _item(bars=((1, 1, 2), (2, 0, 0))))
        ring = [n for n in view.nodes if n.depth == 1]
        assert ring[-1].is_retracted is True


class TestCounts:
    def test_rings_report_the_stored_counts_not_the_drawn_ones(self, fake_repo):
        """The stored counts are what the verdict and score were computed
        from. Recounting the drawing would produce a second, slightly
        different set of numbers, and a diagram that disagrees with the card
        above it is worse than no diagram."""
        fake_repo([_node(1, 0), _node(2, 1), _node(3, 2)])
        item = _item(bars=((1, 2, 143), (2, 48, 1316)))
        view = cs.build_chain(None, _report([item]), item)
        by_depth = {r.depth: r for r in view.rings}
        assert (by_depth[1].retracted, by_depth[1].total) == (2, 143)
        assert (by_depth[2].retracted, by_depth[2].total) == (48, 1316)
        # ...while `drawn` records what actually made it onto the canvas.
        assert by_depth[1].drawn == 1

    def test_only_rings_within_the_scan_depth_appear(self, fake_repo):
        """A depth-3 ring on a depth-2 scan would imply we looked that far."""
        fake_repo([_node(1, 0)])
        item = _item(bars=((1, 0, 5), (2, 0, 9), (3, 0, 20)))
        view = cs.build_chain(None, _report([item], max_depth_used=2), item)
        assert [r.depth for r in view.rings] == [1, 2]

    def test_ring_percent_is_safe_on_an_empty_ring(self, fake_repo):
        fake_repo([_node(1, 0)])
        view = cs.build_chain(None, _report([_item()]), _item())
        assert all(r.percent == 0.0 for r in view.rings)


class TestNodeCap:
    def test_a_chain_past_the_cap_falls_back_to_a_table(self, fake_repo):
        """docs/08 §6.6: "Cap at 200 nodes; beyond that show a table instead
        and say why." Drawing a 200-node subset of a 1,459-node chain without
        saying so would present a sample as the whole."""
        fake_repo([_node(1, 0)] + [_node(i, 1) for i in range(2, 50)])
        item = _item(bars=((1, 2, 143), (2, 48, 1316)))
        view = cs.build_chain(None, _report([item]), item)
        assert view.over_cap is True
        assert view.table_only is True
        assert str(cs.NODE_CAP) in view.coverage_note

    def test_the_note_quotes_the_full_chain_size(self, fake_repo):
        fake_repo([_node(1, 0)])
        item = _item(bars=((1, 2, 143), (2, 48, 1316)))
        view = cs.build_chain(None, _report([item]), item)
        assert "1,459" in view.coverage_note

    def test_a_chain_inside_the_cap_is_drawn(self, fake_repo):
        fake_repo([_node(1, 0)] + [_node(i, 1) for i in range(2, 12)])
        item = _item(bars=((1, 1, 10), (2, 0, 0)))
        view = cs.build_chain(None, _report([item]), item)
        assert view.over_cap is False
        assert view.table_only is False
        assert view.has_graph is True


class TestCoverageNote:
    def test_no_citation_data_is_distinguished_from_a_clean_chain(
        self, fake_repo
    ):
        """41% of real works carry no reference list at all
        (data-inspection.md §10.1), so these must not read the same."""
        fake_repo([_node(1, 0)])
        item = _item(bars=((1, 0, 0), (2, 0, 0)), refs_data=False)
        view = cs.build_chain(None, _report([item]), item)
        assert "no citation data" in view.coverage_note
        assert "41%" in view.coverage_note

    def test_an_empty_reference_list_says_exactly_that(self, fake_repo):
        fake_repo([_node(1, 0)])
        item = _item(bars=((1, 0, 0), (2, 0, 0)), refs_data=True)
        view = cs.build_chain(None, _report([item]), item)
        assert "recorded as empty" in view.coverage_note

    def test_a_populated_chain_never_claims_there_is_no_data(self, fake_repo):
        """refs_data_available comes from paper.refs_fetched_at, which records
        whether an upstream source was ASKED — and citation rows can arrive
        without that. Testing the flag first printed "we hold no citation
        data" above a diagram showing a hundred papers.
        """
        fake_repo([_node(1, 0)] + [_node(i, 1) for i in range(2, 20)])
        item = _item(bars=((1, 1, 18), (2, 1, 12)), refs_data=False)
        view = cs.build_chain(None, _report([item]), item)
        assert view.coverage_note is None

    def test_a_clean_drawn_chain_has_no_note(self, fake_repo):
        fake_repo([_node(1, 0), _node(2, 1)])
        item = _item(bars=((1, 0, 5), (2, 0, 3)))
        view = cs.build_chain(None, _report([item]), item)
        assert view.coverage_note is None


class TestUnmatchedReference:
    def test_a_reference_with_no_paper_has_no_graph(self, fake_repo):
        fake_repo([_node(1, 0)])
        item = _item(verdict=NOT_APPLICABLE, paper_id=None)
        view = cs.build_chain(None, _report([item]), item)
        assert view.has_paper is False
        assert view.has_graph is False
        assert view.nodes == []

    def test_a_book_is_not_described_as_a_paper_missing_its_data(
        self, fake_repo
    ):
        """There is no paper, so "we hold no citation data for this paper"
        would be claiming we looked something up that never existed. The
        template explains the not-applicable case in its own words."""
        fake_repo([])
        item = _item(verdict=NOT_APPLICABLE, paper_id=None, refs_data=False)
        view = cs.build_chain(None, _report([item]), item)
        assert view.coverage_note is None

    def test_an_unverifiable_reference_also_has_no_graph(self, fake_repo):
        fake_repo([])
        item = _item(verdict=UNVERIFIABLE, paper_id=None)
        view = cs.build_chain(None, _report([item]), item)
        assert view.has_paper is False


class TestEdges:
    def test_edges_are_resolved_to_coordinates(self, fake_repo):
        fake_repo([_node(1, 0), _node(2, 1)], edges=[(1, 2)])
        item = _item(bars=((1, 0, 1), (2, 0, 0)))
        view = cs.build_chain(None, _report([item]), item)
        assert len(view.edges) == 1
        edge = view.edges[0]
        assert (edge.x1, edge.y1) == (cs.CENTRE, cs.CENTRE)

    def test_an_edge_marks_whether_it_points_at_a_retraction(self, fake_repo):
        fake_repo([_node(1, 0), _node(2, 1, retracted=True), _node(3, 1)],
                  edges=[(1, 2), (1, 3)])
        item = _item(bars=((1, 1, 2), (2, 0, 0)))
        view = cs.build_chain(None, _report([item]), item)
        assert sorted(e.to_retracted for e in view.edges) == [False, True]

    def test_an_edge_to_a_node_outside_the_cap_is_dropped(self, fake_repo):
        """Drawing a line to a coordinate we never computed would invent a
        node at the canvas origin."""
        fake_repo([_node(1, 0), _node(2, 1)], edges=[(1, 2), (1, 9999)])
        item = _item(bars=((1, 0, 1), (2, 0, 0)))
        view = cs.build_chain(None, _report([item]), item)
        assert len(view.edges) == 1


class TestRetractedList:
    def test_lists_retracted_nodes_excluding_the_centre(self, fake_repo):
        """The centre is the reference the user cited. It appears on its own
        card with its own verdict, and repeating it in "retracted papers in
        this chain" would double-count it."""
        fake_repo([_node(1, 0, retracted=True),
                   _node(2, 1, retracted=True), _node(3, 1)])
        item = _item(bars=((1, 1, 2), (2, 0, 0)))
        view = cs.build_chain(None, _report([item]), item)
        assert [n.paper_id for n in view.retracted_nodes] == [2]

    def test_node_label_names_the_depth_and_the_state(self, fake_repo):
        fake_repo([_node(1, 0), _node(2, 1, retracted=True, title="Bad paper")])
        item = _item(bars=((1, 1, 1), (2, 0, 0)))
        view = cs.build_chain(None, _report([item]), item)
        label = next(n for n in view.nodes if n.depth == 1).label
        assert "Bad paper" in label
        assert "depth 1" in label
        assert "RETRACTED" in label

    def test_a_node_with_no_title_falls_back_to_its_doi(self, fake_repo):
        fake_repo([_node(1, 0), {"paper_id": 2, "depth": 1, "doi": "10.1/x",
                                 "title": None, "is_retracted": False}])
        item = _item(bars=((1, 0, 1), (2, 0, 0)))
        view = cs.build_chain(None, _report([item]), item)
        assert "10.1/x" in next(n for n in view.nodes if n.depth == 1).label


class TestLoadChain:
    def test_returns_none_for_an_unknown_reference_number(self, monkeypatch):
        """404 rather than distinguishing a missing report from a missing
        reference — docs/12 §3 requires that a response not confirm what
        exists."""
        item = _item(seq=1)
        monkeypatch.setattr("app.services.report_service.load_report",
                            lambda conn, pid, **kw: _report([item]))
        assert cs.load_chain(None, "RWHATEVER", 99) is None

    def test_returns_none_for_an_unknown_report(self, monkeypatch):
        monkeypatch.setattr("app.services.report_service.load_report",
                            lambda conn, pid, **kw: None)
        assert cs.load_chain(None, "RNOPE", 1) is None


# ---------------------------------------------------------------------------
# Against the real database
# ---------------------------------------------------------------------------

class TestAgainstRealGraph:
    def test_edges_only_run_one_ring_outward(self, db):
        """Same-depth and back-pointing edges are real citations, but drawn on
        a layered graph they produce a hairball that hides the depth
        structure the diagram exists to show."""
        from app.repositories import citation_repo

        with db.cursor() as cur:
            cur.execute("""
                SELECT citing_paper_id FROM citation
                GROUP BY citing_paper_id HAVING COUNT(*) BETWEEN 4 AND 20
                LIMIT 1
            """)
            row = cur.fetchone()
        if row is None:
            pytest.skip("no citation graph loaded")
        paper_id = row[0]

        nodes = citation_repo.chain_nodes_for_paper(db, paper_id, max_depth=2,
                                                    node_cap=201)
        depth_of = {n["paper_id"]: n["depth"] for n in nodes}
        edges = citation_repo.chain_edges_for_paper(db, paper_id, max_depth=2)
        for citing, cited in edges:
            if citing in depth_of and cited in depth_of:
                assert depth_of[cited] == depth_of[citing] + 1

    def test_the_node_cap_keeps_the_retracted_papers(self, db):
        """Load-bearing, and easy to mistake for presentation: the ORDER BY
        sorts retracted first within each depth, so a truncated result still
        lists every retraction the counts report. Reordering it would turn a
        complete table into an arbitrary sample while leaving the counts
        beside it unchanged."""
        from app.repositories import citation_repo

        # A paper citing at least one retraction AND enough clean papers that
        # a cap set just above the retracted count has to drop some of them —
        # otherwise the cap never bites and the test proves nothing.
        with db.cursor() as cur:
            cur.execute("""
                SELECT c.citing_paper_id,
                       SUM(p.is_retracted = TRUE)  AS retracted,
                       COUNT(*)                    AS total
                  FROM citation c
                  JOIN paper p ON p.paper_id = c.cited_paper_id
                 GROUP BY c.citing_paper_id
                HAVING retracted >= 1 AND total >= retracted + 5
                 LIMIT 1
            """)
            row = cur.fetchone()
        if row is None:
            pytest.skip("no suitable chain in the graph")
        paper_id = row[0]

        full = citation_repo.chain_nodes_for_paper(db, paper_id, max_depth=1,
                                                   node_cap=10_000)
        retracted_full = sum(1 for n in full if n["is_retracted"])
        assert retracted_full >= 1
        # The cap keeps the centre plus the retracted papers and nothing else,
        # so a clean paper provably had to be dropped.
        cap = retracted_full + 1
        assert len(full) > cap

        capped = citation_repo.chain_nodes_for_paper(
            db, paper_id, max_depth=1, node_cap=cap)
        assert len(capped) == cap
        assert sum(1 for n in capped if n["is_retracted"]) == retracted_full

    @pytest.mark.parametrize("bad_depth", [0, 4, -1, "2"])
    def test_rejects_a_depth_outside_the_supported_range(self, db, bad_depth):
        from app.repositories import citation_repo

        with pytest.raises(ValueError):
            citation_repo.chain_edges_for_paper(db, 1, max_depth=bad_depth)
