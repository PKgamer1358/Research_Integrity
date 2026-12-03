"""Comprehensive tests for the Report Download feature (PDF, CSV, Annotated TXT, Print, Security)."""

from __future__ import annotations

import base64
import csv
import io
import re
import time
import zlib
from datetime import date, datetime

import pytest

from app import create_app
from app.integrity.scoring import (
    CHAIN_RISK,
    CLEAN,
    CONCERN,
    NOT_APPLICABLE,
    RETRACTED,
    UNVERIFIABLE,
    VENUE_FLAG,
)
from app.services import export_service as ex
from app.services import report_service
from app.services.report_service import DepthBar, ReportItemView, ReportView, SourceRow
from app.web.verdicts import presentation
from tests.test_auth import (
    OTHER_PASSWORD,
    csrf_from,
    live_db,  # noqa: F401
    register_and_login,
)


def _extract_pdf_text(pdf: bytes) -> str:
    """Extract drawn text from a reportlab PDF."""
    chunks = []
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", pdf, re.S):
        data = match.group(1)
        try:
            data = base64.a85decode(data.strip(), adobe=True)
        except Exception:
            pass
        try:
            data = zlib.decompress(data)
        except Exception:
            pass
        chunks.append(data.decode("latin-1"))
    blob = " ".join(chunks)
    strings = re.findall(r"\((?:\\.|[^()\\])*\)", blob)
    return " ".join(s[1:-1] for s in strings)


def _item(seq: int, verdict: str, **kwargs) -> ReportItemView:
    look = presentation(verdict)
    defaults = dict(
        seq=seq,
        verdict=verdict,
        headline=look.headline,
        label=look.label,
        icon=look.icon,
        css_key=verdict.lower(),
        raw_reference=f"Doe J, Smith A. Study number {seq}. Academic Journal. 2021.",
        title=f"Study number {seq}: Empirical Verification",
        authors=["Jane Doe", "Alice Smith"],
        doi=f"10.1000/test.{seq}",
        pub_year=2021,
        venue_name="Journal of Verification",
        venue_publisher="Academic Press",
        match_confidence=0.98 if verdict != UNVERIFIABLE else None,
        match_method="doi_exact" if verdict != UNVERIFIABLE else "none",
        sources=[
            SourceRow("Retraction Watch", "retracted" if verdict == RETRACTED else "no notice recorded", "positive" if verdict == RETRACTED else "negative"),
            SourceRow("Crossref", "retracted" if verdict == RETRACTED else "no notice recorded", "positive" if verdict == RETRACTED else "negative"),
        ],
    )
    defaults.update(kwargs)
    return ReportItemView(**defaults)


def _rich_report() -> ReportView:
    items = [
        _item(
            1,
            RETRACTED,
            notices=[{
                "nature": "Retraction Notice",
                "retraction_date": date(2023, 5, 14),
                "notice_doi": "10.1000/retract.1",
                "reasons": "Data fabrication; Duplication of images",
            }],
            risk_score=100.0,
            refs_data_available=True,
            chain_nodes_total=12,
        ),
        _item(
            2,
            CONCERN,
            notices=[{
                "nature": "Expression of Concern",
                "retraction_date": date(2024, 1, 10),
                "notice_doi": "10.1000/concern.2",
                "reasons": "Statistical anomalies under review",
            }],
            risk_score=65.0,
        ),
        _item(
            3,
            CLEAN,
            risk_score=0.0,
            refs_data_available=True,
            chain_nodes_total=25,
            depth_bars=[DepthBar(1, 0, 12), DepthBar(2, 0, 13)],
        ),
        _item(
            4,
            UNVERIFIABLE,
            title=None,
            authors=[],
            doi=None,
            pub_year=None,
            venue_name=None,
            venue_publisher=None,
            attempted=["DOI extraction", "Crossref bibliographic search"],
            diagnostic_reason="No standard DOI found and title similarity below 82% threshold.",
            sources=[SourceRow("Crossref", "no record of this paper", "unknown")],
        ),
    ]
    return ReportView(
        report_id=42,
        public_id="R123456TESTREPORT7890",
        score=58,
        band="HIGH",
        band_css="high",
        created_at=datetime(2026, 12, 1, 10, 15),
        submitted_at=datetime(2026, 12, 1, 10, 14),
        document_title="Automated Biosafety Manuscript Analysis",
        max_depth_used=2,
        nodes_visited=37,
        method_version="v1",
        is_partial=False,
        needs_recompute=False,
        reference_count=4,
        counts={
            RETRACTED: 1,
            CONCERN: 1,
            VENUE_FLAG: 0,
            CHAIN_RISK: 0,
            CLEAN: 1,
            UNVERIFIABLE: 1,
            NOT_APPLICABLE: 0,
        },
        items=items,
        data_asof=datetime(2026, 12, 1),
        data_age_days=0,
        distinct_papers=41,
    )


@pytest.fixture
def client(env):
    from datetime import timezone
    from flask import g
    from app.services.auth_service import CurrentUser

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    def _inject_user():
        g.current_user = CurrentUser(
            user_id=1,
            public_id="U_TEST_DL",
            email="dl@university.edu",
            display_name="Downloader",
            role="user",
            is_email_verified=True,
            session_id=1,
            session_created_at=datetime.now(timezone.utc),
        )

    app.before_request_funcs[None].insert(2, _inject_user)
    with app.test_client() as c:
        yield c


class TestReportPageDownloadUI:
    def test_report_page_renders_download_section_and_four_buttons(self, client):
        resp = client.get("/report/demo")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert "Download Your Integrity Report" in html
        assert "Download PDF Report" in html
        assert "Download CSV Results" in html
        assert "Download Annotated References" in html
        assert "Print Report" in html
        assert "/report/demo/export.pdf" in html
        assert "/report/demo/export.csv" in html
        assert "/report/demo/export.txt" in html
        assert "RIC_Integrity_Report_demo.pdf" in html


class TestPdfExportCompleteness:
    def test_pdf_contains_all_required_sections_and_retracted_and_clean(self):
        pytest.importorskip("reportlab")
        report = _rich_report()
        pdf_bytes = ex.to_pdf(report)
        assert pdf_bytes[:5] == b"%PDF-"
        assert b"%%EOF" in pdf_bytes[-1024:]

        text = _extract_pdf_text(pdf_bytes)
        assert "RESEARCH INTEGRITY CHECKER" in text
        assert "R123456TESTREPORT7890" in text
        assert "Automated Biosafety Manuscript Analysis" in text
        assert "Submission Date" in text
        assert "58" in text and "HIGH" in text
        assert "RETRACTED" in text and "CONCERN" in text
        assert "CLEAN" in text and "UNVERIFIABLE" in text
        assert "Data fabrication" in text
        assert "10.1000/test.1" in text
        assert "10.1000/test.3" in text  # CLEAN item included in details
        assert "Jane Doe" in text
        assert "Verified clean and non-applicable references" in text
        assert "Citation metadata coverage" in text
        assert "Important limitations" in text
        assert "page 1 of " in text

    def test_pdf_download_route_headers_and_filename(self, client):
        pytest.importorskip("reportlab")
        resp = client.get("/report/demo/export.pdf")
        assert resp.status_code == 200
        assert resp.mimetype == "application/pdf"
        assert 'filename="RIC_Integrity_Report_demo.pdf"' in resp.headers.get("Content-Disposition", "")
        assert resp.headers.get("Cache-Control") == "no-store"
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.data[:5] == b"%PDF-"


class TestCsvExportCompleteness:
    def test_csv_includes_all_required_columns_and_data(self):
        report = _rich_report()
        body = ex.to_csv(report)
        rows = [r for r in csv.reader(io.StringIO(body)) if r and not r[0].startswith("#")]
        header = rows[0]

        for required_col in (
            "reference_number",
            "paper_title",
            "authors",
            "publication_year",
            "doi",
            "journal_or_conference",
            "verification_status",
            "match_confidence_pct",
            "retraction_reason",
            "sources_consulted",
            "diagnostic_explanation",
        ):
            assert required_col in header

        assert len(rows) == 5  # header + 4 references
        row1 = dict(zip(header, rows[1]))
        assert row1["reference_number"] == "1"
        assert row1["authors"] == "Jane Doe; Alice Smith"
        assert row1["verification_status"] == RETRACTED
        assert "Data fabrication" in row1["retraction_reason"]
        assert "Retraction Watch=retracted" in row1["sources_consulted"]
        assert "Retraction Notice" in row1["diagnostic_explanation"]

        row3 = dict(zip(header, rows[3]))
        assert row3["verification_status"] == CLEAN
        assert row3["doi"] == "10.1000/test.3"
        assert "no retraction notices" in row3["diagnostic_explanation"].lower()

    def test_csv_download_route_headers_and_filename(self, client):
        resp = client.get("/report/demo/export.csv")
        assert resp.status_code == 200
        assert "text/csv" in resp.content_type
        assert 'filename="RIC_Integrity_Results_demo.csv"' in resp.headers.get("Content-Disposition", "")
        assert resp.headers.get("Cache-Control") == "no-store"
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"


class TestAnnotatedReferencesExport:
    def test_annotated_export_preserves_text_with_verdicts_and_explanations(self):
        report = _rich_report()
        txt = ex.to_annotated_text(report)
        assert "[RETRACTED]" in txt
        assert "Data fabrication" in txt
        assert "Verdict: CLEAN (" in txt
        assert "Verdict: RETRACTED (" in txt
        assert "Study number 1." in txt
        assert "Study number 3." in txt

    def test_annotated_download_route_headers_and_filename(self, client):
        resp = client.get("/report/demo/export.txt")
        assert resp.status_code == 200
        assert "text/plain" in resp.content_type
        assert 'filename="RIC_Annotated_References_demo.txt"' in resp.headers.get("Content-Disposition", "")


class TestEmptyAndLargeReports:
    def test_empty_report_exports_all_formats_cleanly(self, client, monkeypatch):
        empty = ReportView(
            report_id=1,
            public_id="REMPTYREPORT0000000001",
            score=0,
            band="LOW",
            band_css="low",
            created_at=datetime(2026, 12, 1, 10, 0),
            max_depth_used=2,
            nodes_visited=0,
            method_version="v1",
            is_partial=False,
            needs_recompute=False,
            reference_count=0,
            counts={v: 0 for v in (RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK, CLEAN, UNVERIFIABLE, NOT_APPLICABLE)},
            items=[],
        )

        class _Conn:
            def close(self): pass

        monkeypatch.setattr("app.repositories.db.connect", lambda **kw: _Conn())
        monkeypatch.setattr(report_service, "load_report", lambda conn, pid, **kw: empty if pid == empty.public_id else None)

        assert client.get(f"/report/{empty.public_id}").status_code == 200
        assert client.get(f"/report/{empty.public_id}/export.pdf").status_code == 200
        assert client.get(f"/report/{empty.public_id}/export.csv").status_code == 200
        assert client.get(f"/report/{empty.public_id}/export.txt").status_code == 200

    def test_large_report_250_references_paginates_and_performs_fast(self):
        pytest.importorskip("reportlab")
        items = [
            _item(i, RETRACTED if i % 50 == 0 else CLEAN)
            for i in range(1, 251)
        ]
        large = ReportView(
            report_id=2,
            public_id="RLARGEREPORT0000000250",
            score=22,
            band="LOW",
            band_css="low",
            created_at=datetime(2026, 12, 1, 10, 0),
            max_depth_used=2,
            nodes_visited=500,
            method_version="v1",
            is_partial=False,
            needs_recompute=False,
            reference_count=250,
            counts={RETRACTED: 5, CONCERN: 0, VENUE_FLAG: 0, CHAIN_RISK: 0, CLEAN: 245, UNVERIFIABLE: 0, NOT_APPLICABLE: 0},
            items=items,
            distinct_papers=750,
        )

        t0 = time.perf_counter()
        pdf_bytes = ex.to_pdf(large)
        csv_text = ex.to_csv(large)
        txt_text = ex.to_annotated_text(large)
        elapsed = time.perf_counter() - t0

        assert elapsed < 5.0
        assert pdf_bytes[:5] == b"%PDF-"
        assert pdf_bytes.count(b"/Type /Page") - pdf_bytes.count(b"/Type /Pages") >= 5
        csv_rows = [r for r in csv.reader(io.StringIO(csv_text)) if r and not r[0].startswith("#")]
        assert len(csv_rows) == 251
        assert "250. Doe J, Smith A." in txt_text


class TestExportSecurityAndAccessControl:
    @pytest.mark.parametrize("bad_id", [
        "..%2f..%2fetc%2fpasswd",
        "bad\"filename",
        "id;drop_table",
        "R_WITH_SPACE 123",
        "x" * 65,
    ])
    def test_invalid_public_ids_and_traversal_attempts_return_404(self, client, bad_id):
        for suffix in ("pdf", "csv", "txt"):
            assert client.get(f"/report/{bad_id}/export.{suffix}").status_code == 404

    def test_unauthenticated_and_cross_user_cannot_download_owned_report_exports(self, live_db):
        app = create_app()
        app.config["TESTING"] = True
        owner = app.test_client()
        register_and_login(owner, live_db)
        page = owner.get("/check").get_data(as_text=True)
        resp = owner.post("/check", data={
            "csrf_token": csrf_from(page),
            "references": "Goodfellow I, Bengio Y. Deep Learning. MIT Press, 2016.",
        })
        if resp.status_code != 302:
            pytest.skip("submission pipeline unavailable")
        report_id = resp.headers["Location"].rsplit("/", 1)[-1]

        # Owner can download all 3 formats
        for suffix in ("pdf", "csv", "txt"):
            r_owner = owner.get(f"/report/{report_id}/export.{suffix}")
            assert r_owner.status_code == 200

        # Unauthenticated visitor is redirected to /login
        anon = app.test_client()
        for suffix in ("pdf", "csv", "txt"):
            r_anon = anon.get(f"/report/{report_id}/export.{suffix}")
            assert r_anon.status_code == 302
            assert "/login" in r_anon.headers["Location"]

        # Cross-user gets 404 on all 3 formats
        other = app.test_client()
        register_and_login(other, live_db, password=OTHER_PASSWORD)
        for suffix in ("pdf", "csv", "txt"):
            assert other.get(f"/report/{report_id}/export.{suffix}").status_code == 404
