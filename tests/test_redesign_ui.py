"""Regression tests for the redesigned academic Research Integrity Checker UI."""

from __future__ import annotations

import io
import zipfile
import pytest

from app import create_app
from app.extraction.docx import extract_docx_text
from app.security.uploads import ALLOWED_EXTENSIONS, UploadRejected, validate


@pytest.fixture
def client():
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as c:
        yield c


def _make_dummy_docx(text: str) -> bytes:
    """Create an in-memory DOCX file with a single paragraph."""
    xml_content = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p>
      <w:r>
        <w:t>{text}</w:t>
      </w:r>
    </w:p>
  </w:body>
</w:document>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", xml_content)
    return buf.getvalue()


class TestRedesignedUI:
    """Verify all redesigned views, routes, navigation and upload formats."""

    def test_landing_page_renders_academic_branding(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        # Core branding and hero subtitle
        assert "Research Integrity Checker" in html
        assert "Verify research references. Identify retracted publications. Make informed academic decisions." in html
        assert "Check References" in html
        assert "Upload Research Paper" in html

        # 3 Feature Cards
        assert "Retraction Detection" in html
        assert "Citation Network Analysis" in html
        assert "Explainable Integrity Reports" in html

        # 3-Step Process
        assert "Upload or Enter References" in html
        assert "Examine Academic Sources" in html
        assert "Review Integrity & Citation Risks" in html

        # Ordinary user view must NOT expose lab / internal project jargon
        assert "RV College of Engineering" not in html
        assert "DBMS Laboratory project" not in html

    def test_check_page_has_two_tabs_and_progress_stages(self, client):
        resp = client.get("/check")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        # Two distinct options
        assert "Option A: Upload Document" in html
        assert "Option B: Enter References" in html

        # Format pills and limits
        assert "PDF" in html
        assert "DOCX" in html
        assert "BibTeX" in html
        assert "RIS" in html
        assert "10 MB" in html

        # 5-stage progress indicator
        assert "Extracting references" in html
        assert "Identifying research papers" in html
        assert "Checking retraction records" in html
        assert "Examining citation relationships" in html
        assert "Preparing your integrity report" in html

        # Traversal depth selector
        assert "Standard Analysis — 2 Levels" in html
        assert "Deep Traversal — 3 Levels" in html

    def test_upload_route_redirects_to_check_upload_tab(self, client):
        resp = client.get("/upload")
        assert resp.status_code in (301, 302)
        assert resp.headers["Location"].endswith("/check?mode=upload")

    def test_check_page_mode_upload_query(self, client):
        resp = client.get("/check?mode=upload")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "Option A: Upload Document" in html

    def test_about_page_renders_academic_sources_and_ethics(self, client):
        resp = client.get("/about")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert "About — Research Integrity Checker" in html
        assert "Safeguarding the Scholarly Record" in html
        assert "Crossref & OpenAlex" in html
        assert "Europe PMC & PubMed" in html
        assert "Semantic Scholar & OpenAIRE" in html
        assert "Retraction Watch Database" in html
        assert "Zero manuscript retention" in html

    def test_my_reports_requires_login(self, client):
        resp = client.get("/my-reports")
        assert resp.status_code in (301, 302)
        assert "/login" in resp.headers["Location"]

    def test_navigation_bar_links(self, client):
        resp = client.get("/")
        html = resp.get_data(as_text=True)

        # Nav links
        assert 'href="/"' in html or "Home" in html
        assert "Check a Paper" in html
        assert "Upload Document" in html
        assert "My Reports" in html
        assert "How It Works" in html
        assert "About" in html

        # Query console must not be present in main user navigation
        assert '<a href="/query"' not in html
        assert ">Query console<" not in html

    def test_docx_validation_and_text_extraction(self):
        assert ".docx" in ALLOWED_EXTENSIONS

        dummy_text = "References\n[1] Smith et al. Machine Learning Integrity, 2023.\n[2] Doe et al. Deep Networks, 2022."
        docx_bytes = _make_dummy_docx(dummy_text)

        # Upload validation
        validated = validate(
            docx_bytes,
            filename="manuscript_test.docx",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            max_bytes=10 * 1024 * 1024,
        )
        assert validated.extension == ".docx"
        assert not validated.is_pdf

        # Text extraction
        extracted = extract_docx_text(docx_bytes)
        assert "Smith et al. Machine Learning Integrity, 2023." in extracted

    def test_corrupted_docx_rejected(self):
        corrupt_bytes = b"PK\x03\x04corrupted_zip_payload_with_no_document_xml_here"
        with pytest.raises(UploadRejected):
            validate(
                corrupt_bytes,
                filename="bad.docx",
                content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                max_bytes=10 * 1024 * 1024,
            )
