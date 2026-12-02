"""Tests for the focused Explainable Retraction Integrity Graph.

Covers:
1. Submission with one directly cited confirmed retracted reference (Submitted Paper at Level 0).
2. Submission with multiple retracted references as separate branches.
3. Indirectly connected retracted paper through intermediate connecting paper (NOT marked RETRACTED).
4. Pruning of ordinary CLEAN and UNVERIFIABLE papers when a submission mixes retracted + clean refs.
5. Submission with no retracted references ("No retracted references were identified in this submission.").
6. Submission with unavailable retraction/citation metadata or provider failures.
7. Pruned `retraction_paths_raw` cycle safety and dead-end exclusion.
8. Missing retraction reasons, missing DOI handling, and multi-notice deduplication.
9. Node details completeness (authors, year, venue, retraction date/reason, notice URL, sources).
10. /report/<id>/graph, /report/<id>/graph-data, authorization (404), 503 handling, demo graph, and PDF compatibility.
11. Multi-provider citation retrieval tests (OpenAlex, Crossref, S2, no-DOI, provider errors).
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.integrity.scoring import CHAIN_RISK, CLEAN, RETRACTED, UNVERIFIABLE
from app.services import chain_service as cs
from app.services.export_service import to_pdf
from app.services.report_service import DepthBar, ReportItemView, ReportView


def _mock_item(
    seq=1,
    verdict=CHAIN_RISK,
    *,
    paper_id=74071,
    title="Fixture Paper A",
    doi="10.9999/fixture.a",
    bars=((1, 1, 3), (2, 1, 2), (3, 1, 2)),
    refs_data_available=True,
    **kwargs,
) -> ReportItemView:
    depth_bars = [DepthBar(d, r, t) for d, r, t in bars]
    return ReportItemView(
        seq=seq,
        verdict=verdict,
        headline=verdict.title(),
        label=verdict,
        icon="chains",
        css_key=verdict.lower(),
        raw_reference=f"Author. {title}. 2020. {doi or ''}",
        paper_id=paper_id,
        title=title,
        doi=doi,
        depth_bars=depth_bars,
        chain_retracted_total=sum(r for _, r, _ in bars),
        chain_nodes_total=sum(t for _, _, t in bars),
        refs_data_available=refs_data_available,
        **kwargs,
    )


def _mock_report(items, public_id="R0TESTEXPLAINABLEGRAPH0000", document_title="Submitted Manuscript", **kwargs) -> ReportView:
    defaults = dict(
        report_id=1001,
        public_id=public_id,
        score=45,
        band="HIGH",
        band_css="high",
        created_at=datetime(2026, 12, 1, 12, 0, 0),
        max_depth_used=3,
        nodes_visited=8,
        method_version="v1",
        is_partial=False,
        needs_recompute=False,
        reference_count=len(items),
        counts={"RETRACTED": sum(1 for i in items if i.verdict == RETRACTED)},
        items=items,
        document_title=document_title,
    )
    defaults.update(kwargs)
    return ReportView(**defaults)


@pytest.fixture
def client():
    from datetime import timezone
    from flask import g
    from app import create_app
    from app.services.auth_service import CurrentUser

    app = create_app()
    app.config["TESTING"] = True

    def _inject_user():
        g.current_user = CurrentUser(
            user_id=1,
            public_id="U_TEST_GRAPH",
            email="graph@university.edu",
            display_name="Graph Tester",
            role="user",
            is_email_verified=True,
            session_id=1,
            session_created_at=datetime.now(timezone.utc),
        )

    app.before_request_funcs[None].insert(2, _inject_user)
    return app.test_client()


class TestSubmissionRetractionGraph:
    def test_1_single_directly_cited_retracted_reference(self, monkeypatch):
        """Submission with one direct retracted ref shows Submitted Paper (Level 0) -> Retracted Paper (RED)."""
        fake_raw = {
            "nodes": [
                {
                    "paper_id": 10,
                    "doi": "10.1000/ret.1",
                    "title": "Retracted Direct Study",
                    "pub_year": 2020,
                    "venue_name": "Journal of Examples",
                    "depth": 1,
                    "direction": "direct_retracted",
                    "is_retracted": True,
                    "retraction_date": "2023-05-01",
                    "retraction_nature": "Retraction",
                    "notice_doi": "10.1000/notice.1",
                },
            ],
            "edges": [],
            "edge_sources": {},
            "authors": {10: ["Jane Doe", "John Smith"]},
            "reasons": {10: ["Data fabrication"]},
        }
        monkeypatch.setattr("app.repositories.citation_repo.retraction_paths_raw", lambda *a, **k: fake_raw)

        item = _mock_item(seq=1, paper_id=10, verdict=RETRACTED, title="Retracted Direct Study", doi="10.1000/ret.1")
        report = _mock_report([item])

        view = cs.build_report_retraction_graph(None, report)
        assert view.summary.retracted_references_found == 1
        assert view.summary.directly_cited_retracted == 1
        assert view.summary.indirectly_connected_retracted == 0
        assert len(view.nodes) == 2  # Submitted Paper + Retracted node
        root = [n for n in view.nodes if n.depth == 0][0]
        ret = [n for n in view.nodes if n.verdict == RETRACTED][0]
        assert root.verdict == "SUBMITTED"
        assert root.id == "node_submitted"
        assert ret.color == "#DC2626"
        assert ret.authors == "Jane Doe, John Smith"
        assert ret.notice_url == "https://doi.org/10.1000/notice.1"
        assert "Data fabrication" in ret.retraction_reason
        assert len(view.edges) == 1
        assert view.edges[0].source == "node_submitted"
        assert view.edges[0].target == "node_10"
        assert view.edges[0].to_retracted is True

    def test_2_multiple_retracted_references_as_separate_branches(self, monkeypatch):
        """Multiple direct + indirect retracted refs form distinct branches without clutter."""
        fake_raw = {
            "nodes": [
                {"paper_id": 10, "doi": "10.1/r1", "title": "Direct Retracted 1", "depth": 1, "is_retracted": True},
                {"paper_id": 20, "doi": "10.1/r2", "title": "Direct Retracted 2", "depth": 1, "is_retracted": True},
                {"paper_id": 30, "doi": "10.1/c1", "title": "Connecting Paper", "depth": 1, "is_retracted": False},
                {"paper_id": 40, "doi": "10.1/r3", "title": "Indirect Retracted 3", "depth": 2, "is_retracted": True},
            ],
            "edges": [(30, 40)],
            "edge_sources": {(30, 40): "openalex"},
            "authors": {},
            "reasons": {10: ["Plagiarism"], 20: ["Fake peer review"], 40: ["Image manipulation"]},
        }
        monkeypatch.setattr("app.repositories.citation_repo.retraction_paths_raw", lambda *a, **k: fake_raw)

        items = [
            _mock_item(seq=1, paper_id=10, verdict=RETRACTED),
            _mock_item(seq=2, paper_id=20, verdict=RETRACTED),
            _mock_item(seq=3, paper_id=30, verdict=CHAIN_RISK),
        ]
        view = cs.build_report_retraction_graph(None, _mock_report(items))

        assert view.summary.retracted_references_found == 3
        assert view.summary.directly_cited_retracted == 2
        assert view.summary.indirectly_connected_retracted == 1
        assert view.summary.connecting_papers_count == 1

        by_pid = {n.paper_id: n for n in view.nodes}
        assert by_pid[10].verdict == RETRACTED
        assert by_pid[20].verdict == RETRACTED
        assert by_pid[30].verdict == CHAIN_RISK  # Intermediate paper is NOT marked RETRACTED
        assert by_pid[30].is_retracted is False
        assert by_pid[40].verdict == RETRACTED

        edge_pairs = {(e.source, e.target) for e in view.edges}
        assert ("node_submitted", "node_10") in edge_pairs
        assert ("node_submitted", "node_20") in edge_pairs
        assert ("node_submitted", "node_30") in edge_pairs
        assert ("node_30", "node_40") in edge_pairs

    def test_3_no_retracted_references_message(self, monkeypatch):
        """Submission with only CLEAN papers yields 0 nodes and exact required message."""
        monkeypatch.setattr(
            "app.repositories.citation_repo.retraction_paths_raw",
            lambda *a, **k: {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}},
        )
        items = [
            _mock_item(seq=1, paper_id=101, verdict=CLEAN, title="Clean Paper 1"),
            _mock_item(seq=2, paper_id=102, verdict=CLEAN, title="Clean Paper 2"),
        ]
        view = cs.build_report_retraction_graph(None, _mock_report(items))

        assert view.summary.retracted_references_found == 0
        assert view.summary.directly_cited_retracted == 0
        assert view.summary.indirectly_connected_retracted == 0
        assert view.nodes == []
        assert view.edges == []
        assert view.summary.data_coverage == "No retracted references were identified in this submission."

    def test_4_clean_and_unverifiable_papers_excluded_when_mixed_with_retracted(self, monkeypatch):
        """Ordinary CLEAN and UNVERIFIABLE references must NOT appear as individual nodes."""
        captured_seeds = []

        def fake_paths(conn, seeds, **kw):
            captured_seeds.extend(seeds)
            return {
                "nodes": [{"paper_id": 10, "doi": "10.1/ret", "title": "Retracted", "depth": 1, "is_retracted": True}],
                "edges": [],
                "edge_sources": {},
                "authors": {},
                "reasons": {},
            }

        monkeypatch.setattr("app.repositories.citation_repo.retraction_paths_raw", fake_paths)
        items = [
            _mock_item(seq=1, paper_id=10, verdict=RETRACTED),
            _mock_item(seq=2, paper_id=11, verdict=CLEAN),
            _mock_item(seq=3, paper_id=12, verdict=UNVERIFIABLE, refs_data_available=False),
        ]
        view = cs.build_report_retraction_graph(None, _mock_report(items))

        # Unverified reference 12 is never traversed into citation_repo; clean 11 is excluded from nodes
        assert 12 not in captured_seeds
        node_pids = {n.paper_id for n in view.nodes}
        assert node_pids == {0, 10}
        assert 11 not in node_pids
        assert 12 not in node_pids
        assert view.summary.unavailable_metadata_count == 1

    def test_5_unavailable_retraction_metadata_honesty(self, monkeypatch):
        """When metadata/providers are unavailable and 0 retractions confirmed, report honest caveat."""
        monkeypatch.setattr(
            "app.repositories.citation_repo.retraction_paths_raw",
            lambda *a, **k: {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}},
        )
        items = [
            _mock_item(seq=1, paper_id=None, verdict=UNVERIFIABLE, doi=None, refs_data_available=False),
        ]
        view = cs.build_report_retraction_graph(
            None,
            _mock_report(items),
            hydration_diag={"provider_errors": [{"provider": "OpenAlex", "direction": "lookup", "reason": "ReadTimeout"}]},
        )

        assert view.summary.retracted_references_found == 0
        assert "No retracted references were identified in this submission." in view.summary.data_coverage
        assert "OpenAlex" in view.summary.data_coverage
        assert view.summary.unavailable_metadata_count == 1
        assert view.summary.hydrated is False


class TestRetractionPathPruningAndEdgeCases:
    def test_6_retraction_paths_raw_prunes_clean_dead_ends_and_handles_cycles(self):
        """retraction_paths_raw keeps only retracted targets + minimal paths and ignores cycles/clean branches."""
        from app.repositories import citation_repo

        # Simulated graph:
        #   Seed 1 (clean) -> 2 (clean leaf - DEAD END, must be pruned!)
        #   Seed 1 (clean) -> 3 (clean bridge) -> 4 (RETRACTED!)
        #   Cycle: 3 -> 1 (back edge must NOT loop), 4 -> 5 (post-retracted clean - must NOT keep)
        #   Seed 6 (clean) -> 7 (clean) (DEAD END - must be pruned!)
        edge_map = {
            (1,): [(1, 2, 0, "openalex"), (1, 3, 0, "openalex")],
            (6,): [(6, 7, 0, "openalex")],
            (2, 3, 7): [(3, 4, 1, "crossref"), (3, 1, 0, "openalex")],
            (4,): [(4, 5, 0, "openalex")],
        }

        class FakeCursor:
            description = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                self._sql = sql
                self._params = list(params or [])
                if "FROM   paper p" in sql:
                    self.description = [
                        ("paper_id",), ("doi",), ("title",), ("pub_year",), ("is_retracted",),
                        ("retraction_checked_at",), ("refs_fetched_at",), ("venue_name",),
                        ("venue_kind",), ("retraction_date",), ("retraction_nature",),
                        ("notice_doi",), ("retraction_source",), ("retraction_notes",),
                    ]
                else:
                    self.description = []

            def fetchall(self):
                sql = self._sql
                p = self._params
                if "SELECT paper_id, is_retracted FROM paper" in sql:
                    return [(1, 0), (6, 0)]
                if "FROM   citation c" in sql and "p.is_retracted" in sql:
                    out = []
                    for key, rows in edge_map.items():
                        for r in rows:
                            if r[0] in p:
                                out.append(r)
                    return out
                if "FROM   paper p" in sql:
                    meta = {
                        1: (1, "10.1/1", "Seed Bridge", 2022, 0, None, None, "V1", "journal", None, None, None, None, None),
                        3: (3, "10.1/3", "Mid Bridge", 2021, 0, None, None, "V2", "journal", None, None, None, None, None),
                        4: (4, "10.1/4", "Retracted Leaf", 2019, 1, None, None, "V3", "journal", "2023-01-01", "Retraction", "10.1/n4", "rw", None),
                    }
                    return [meta[pid] for pid in p if pid in meta]
                return []

        class FakeConn:
            def cursor(self):
                return FakeCursor()

        res = citation_repo.retraction_paths_raw(FakeConn(), [1, 6], max_depth=3)
        pids = {n["paper_id"] for n in res["nodes"]}
        assert pids == {1, 3, 4}  # 2, 5, 6, 7 cleanly pruned!
        assert set(res["edges"]) == {(1, 3), (3, 4)}

    def test_7_missing_retraction_reason_and_missing_doi(self, monkeypatch):
        """Retracted node with no reason or missing DOI renders standard message cleanly."""
        fake_raw = {
            "nodes": [
                {"paper_id": 88, "doi": None, "title": "Pre-DOI Retracted", "depth": 1, "is_retracted": True, "retraction_notes": None},
            ],
            "edges": [], "edge_sources": {}, "authors": {88: ["Author X"]}, "reasons": {},
        }
        monkeypatch.setattr("app.repositories.citation_repo.retraction_paths_raw", lambda *a, **k: fake_raw)
        item = _mock_item(paper_id=88, doi=None, verdict=RETRACTED, title="Pre-DOI Retracted")
        view = cs.build_report_retraction_graph(None, _mock_report([item]))

        node = [n for n in view.nodes if n.paper_id == 88][0]
        assert node.doi is None
        assert node.retraction_reason == "Retraction reason not available in the consulted sources."

    def test_8_per_reference_chain_clean_paper_has_no_retracted_nodes(self, monkeypatch):
        """Per-reference build_explainable_graph hides clean neighbors when 0 retracted papers are reachable."""
        monkeypatch.setattr(
            "app.repositories.citation_repo.retraction_paths_raw",
            lambda *a, **k: {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}},
        )
        item = _mock_item(paper_id=50, verdict=CLEAN, title="Clean Reference")
        view = cs.build_explainable_graph(None, _mock_report([item]), item, max_depth=3)

        assert view.nodes == []
        assert view.edges == []
        assert view.summary.retracted_references_found == 0
        assert "No retracted references were identified" in view.summary.data_coverage

    def test_9_deduplicates_node_rows_and_preserves_consulted_sources(self, monkeypatch):
        """Duplicate paper rows collapse to 1 node and ReportItemView.sources surface cleanly."""
        fake_raw = {
            "nodes": [
                {
                    "paper_id": 6, "doi": "10.1016/j.micpro.2020.103534", "title": "Retracted Multi-Notice",
                    "depth": 1, "is_retracted": True, "retraction_date": "2023-06-01",
                    "retraction_nature": "Retraction", "notice_doi": "10.1016/n.1",
                },
                {
                    "paper_id": 6, "doi": "10.1016/j.micpro.2020.103534", "title": "Retracted Multi-Notice",
                    "depth": 1, "is_retracted": True, "retraction_date": "2022-01-01",
                    "retraction_nature": "Retraction", "notice_doi": "10.1016/n.0",
                },
            ],
            "edges": [], "edge_sources": {}, "authors": {6: ["Author A"]}, "reasons": {6: ["Compromised Peer Review"]},
        }
        monkeypatch.setattr("app.repositories.citation_repo.retraction_paths_raw", lambda *a, **k: fake_raw)
        item = _mock_item(paper_id=6, verdict=RETRACTED)
        item.sources = (
            SimpleNamespace(label="Retraction Watch", state="Retracted"),
            SimpleNamespace(label="OpenAlex", state="Consulted"),
        )
        item.checked_at = datetime(2026, 12, 1, 10, 15)
        view = cs.build_report_retraction_graph(None, _mock_report([item]))

        ret_nodes = [n for n in view.nodes if n.paper_id == 6]
        assert len(ret_nodes) == 1
        assert "Retraction Watch" in ret_nodes[0].sources_consulted
        assert "OpenAlex" in ret_nodes[0].sources_consulted
        assert "2026-12-01 10:15" in (ret_nodes[0].verification_timestamp or "")

    def test_10_demo_graph_shows_focused_retraction_branches(self):
        """Demo report graph displays Submitted Paper root + direct and indirect retracted branches only."""
        item = _mock_item(paper_id=101, verdict=RETRACTED)
        report = _mock_report([item], public_id="demo")
        view = cs._build_demo_explainable_graph(report, item)

        verdicts = {n.verdict for n in view.nodes}
        assert "SUBMITTED" in verdicts
        assert "RETRACTED" in verdicts
        assert "CLEAN" not in verdicts
        assert "UNVERIFIABLE" not in verdicts
        assert view.summary.retracted_references_found == 2
        assert view.summary.directly_cited_retracted == 1
        assert view.summary.indirectly_connected_retracted == 1


class TestRetractionGraphApiAndRetrieval:
    def test_11_report_graph_and_api_routes(self, client):
        """/report/demo/graph and /report/demo/graph-data return HTTP 200 without clutter controls."""
        resp_page = client.get("/report/demo/graph")
        assert resp_page.status_code == 200
        html = resp_page.get_data(as_text=True)
        assert "Retracted references found" in html
        assert "Directly cited retracted papers" in html
        assert "Indirectly connected retracted papers" in html
        assert "filter-pill" not in html
        assert "depth-btn-" not in html

        resp_api = client.get("/report/demo/graph-data")
        assert resp_api.status_code == 200
        payload = resp_api.get_json()
        assert payload["summary"]["retracted_references_found"] == 2
        assert all(n["data"]["verdict"] in ("SUBMITTED", "RETRACTED", "CHAIN_RISK") for n in payload["elements"]["nodes"])

    def test_12_api_failure_handling(self, client, monkeypatch):
        """Database unavailability returns 503 JSON safely on both report and item graph-data APIs."""
        monkeypatch.setattr("app.repositories.db.connect", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("DB down")))
        assert client.get("/report/R0ANYREPORTID00000000000/graph-data/1").status_code == 503
        assert client.get("/report/R0ANYREPORTID00000000000/graph-data").status_code == 503

    def test_13_user_authorization_and_ownership(self, client, monkeypatch):
        """Private reports return 404 across graph, chain, and graph-data endpoints."""
        monkeypatch.setattr("app.services.report_service.load_report", lambda conn, pid, **k: None)
        assert client.get("/report/R0PRIVATEUSERREPORT00000/graph").status_code == 404
        assert client.get("/report/R0PRIVATEUSERREPORT00000/graph-data").status_code == 404
        assert client.get("/report/R0PRIVATEUSERREPORT00000/graph-data/1").status_code == 404
        assert client.get("/report/R0PRIVATEUSERREPORT00000/chain/1").status_code == 404

    def test_14_pdf_export_compatibility(self, db):
        """Existing PDF export works cleanly with zero regressions."""
        item = _mock_item()
        pdf_bytes = to_pdf(_mock_report([item]))
        assert pdf_bytes.startswith(b"%PDF") and len(pdf_bytes) > 500

    def test_15_expand_citation_graph_multilevel_and_crossref_fallback(self, monkeypatch):
        """Citation retrieval persists OpenAlex Level 1/2/3 edges and uses Crossref when OA refs empty."""
        from app.clients.crossref import CrossrefWork
        from app.clients.openalex import Work
        from app.services import citation_retrieval_service

        w_root = Work(openalex_id="W1", doi="10.1000/root", title="Root", publication_year=2023, is_retracted=False, referenced_works=[])
        w_citing = Work(openalex_id="W9", doi="10.1000/cit", title="Citing", publication_year=2025, is_retracted=False, referenced_works=["W1"])

        class FakeOA:
            def get_work_by_doi(self, d):
                return w_root

            def get_works_by_dois(self, ds):
                return []

            def get_citing_works(self, oa_id, max_results=25):
                return [w_citing]

        class FakeCR:
            def get_work(self, d):
                return CrossrefWork(doi=d, title="Root", publication_year=2023, reference_dois=["10.1000/ref1"])

        class FakeCursor:
            description = [("paper_id",), ("doi",), ("openalex_id",), ("pubmed_id",), ("title",), ("refs_fetched_at",)]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                self._sql = sql

            def fetchall(self):
                if "pubmed_id" in getattr(self, "_sql", ""):
                    return [(10, "10.1000/root", None, None, "Root", None)]
                return []

        class FakeConn:
            def cursor(self):
                return FakeCursor()

        calls = []
        monkeypatch.setattr("app.repositories.paper_repo.find_many_by_doi", lambda c, ds: {})
        monkeypatch.setattr("app.repositories.paper_repo.find_many_by_openalex_id", lambda c, oas: {})
        monkeypatch.setattr("app.repositories.paper_repo.upsert_authors_for_paper", lambda c, p, a: None)
        monkeypatch.setattr("app.repositories.paper_repo.ingest_paper", lambda c, **kw: {"10.1000/ref1": 20, "10.1000/cit": 30}.get(kw.get("doi"), 99))
        monkeypatch.setattr("app.repositories.paper_repo.ingest_citations", lambda c, edges, source="openalex": calls.append((source, list(edges))))
        monkeypatch.setattr("app.repositories.paper_repo.mark_refs_fetched", lambda c, p: None)
        monkeypatch.setattr("app.repositories.paper_repo.mark_retraction_checked", lambda c, p: None)

        clients = SimpleNamespace(openalex=FakeOA(), crossref=FakeCR(), semantic_scholar=None, europe_pmc=None, redis=None)
        res = citation_retrieval_service.expand_citations_for_papers(FakeConn(), [10], depth=1, clients=clients)
        assert res.outgoing_added == 1
        assert res.incoming_added == 1
        assert ("crossref", [(10, 20)]) in calls
        assert ("openalex", [(30, 10)]) in calls
