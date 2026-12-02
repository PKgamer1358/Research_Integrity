"""Regression tests for the login-first, light academic SaaS Research Integrity Checker UI."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime, timezone

import pytest
from flask import g

from app import create_app
from app.extraction.docx import extract_docx_text
from app.security.uploads import ALLOWED_EXTENSIONS, UploadRejected, validate
from app.services.auth_service import CurrentUser


@pytest.fixture
def client():
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as c:
        yield c


def _make_auth_client(role: str):
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    def _inject_user():
        g.current_user = CurrentUser(
            user_id=1 if role == "user" else 2,
            public_id="U_TEST_01" if role == "user" else "U_ADMIN_01",
            email="researcher@university.edu" if role == "user" else "admin@university.edu",
            display_name="Dr. Researcher" if role == "user" else "Admin User",
            role=role,
            is_email_verified=True,
            session_id=10,
            session_created_at=datetime.now(timezone.utc),
        )

    # Insert after load_current_user & enforce_csrf, before require_auth_by_default
    app.before_request_funcs[None].insert(2, _inject_user)

    return app.test_client()


@pytest.fixture
def user_client():
    with _make_auth_client("user") as c:
        yield c


@pytest.fixture
def admin_client():
    with _make_auth_client("admin") as c:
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


class TestLoginFirstFlow:
    """Verify unauthenticated access is gated behind /login."""

    def test_root_redirects_unauthenticated_to_login(self, client):
        resp = client.get("/")
        assert resp.status_code in (301, 302)
        assert "/login" in resp.headers["Location"]

    @pytest.mark.parametrize("path", ["/dashboard", "/check", "/my-reports", "/how-it-works", "/account"])
    def test_protected_routes_redirect_to_login(self, client, path):
        resp = client.get(path)
        assert resp.status_code in (301, 302)
        assert "/login" in resp.headers["Location"]

    def test_login_page_minimal_academic_design(self, client):
        resp = client.get("/login")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert 'data-theme="dark"' in html
        assert "Research Integrity Checker" in html
        assert "Verify references. Protect research integrity." in html
        assert "Sign In" in html
        assert "Create an account" in html
        assert 'data-toggle-password="login-password"' in html
        # No unimplemented Forgot Password link and no protected nav items
        nav_section = html.split('<nav class="site-nav"')[1].split("</nav>")[0]
        assert "Forgot password" not in html
        assert "Sign out" not in nav_section
        assert "My Reports" not in nav_section
        assert "Dashboard" not in nav_section
        # No-cache headers prevent browser Back button leaks after logout
        assert "no-store" in resp.headers.get("Cache-Control", "")

    def test_authenticated_root_redirects_by_role(self, user_client, admin_client):
        user_resp = user_client.get("/")
        assert user_resp.status_code in (301, 302)
        assert user_resp.headers["Location"].endswith("/dashboard")

        admin_resp = admin_client.get("/")
        assert admin_resp.status_code in (301, 302)
        assert "/admin" in admin_resp.headers["Location"]

    def test_normal_user_blocked_from_admin(self, user_client):
        resp = user_client.get("/admin/")
        assert resp.status_code == 404


class TestRedesignedAuthenticatedUI:
    """Verify authenticated dashboard, navigation, check page, and uploads."""

    def test_dashboard_renders_stats_and_quick_actions(self, user_client):
        resp = user_client.get("/dashboard")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert "Welcome back, Dr. Researcher" in html
        assert "Documents Checked" in html
        assert "References Examined" in html
        assert "Retracted References" in html
        assert "Unverifiable References" in html
        assert "Check References" in html
        assert "My Reports" in html
        assert "Recent Integrity Reports" in html

    def test_navigation_bar_links_when_authenticated(self, user_client):
        resp = user_client.get("/dashboard")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert "Dashboard" in html
        assert "Check References" in html
        assert "Check a Paper" not in html
        assert "My Reports" in html
        assert "How It Works" in html
        assert "About" in html
        assert "Account" in html
        assert "Sign out" in html

        # Query console must not be present in main user navigation
        assert '<a href="/query"' not in html
        assert ">Query console<" not in html

    def test_check_page_is_unified_without_tabs(self, user_client):
        resp = user_client.get("/check")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert "Check References" in html
        assert "Upload a research document or paste references to verify their integrity." in html
        assert "Option A:" not in html
        assert "Option B:" not in html
        assert "Upload Document" in html
        assert "Browse Files" in html
        assert "Paste References" in html
        assert 'placeholder="Paste your references or DOI list here..."' in html
        assert "Advanced Verification Settings" in html
        assert "Start Verification" in html
        assert "Extracting references" in html
        assert "Identifying research papers" in html
        assert "Checking retraction records" in html
        assert "Examining citation relationships" in html
        assert "Preparing your integrity report" in html
        assert "Standard Analysis — 2 Levels" in html
        assert "Deep Traversal — 3 Levels" in html

    def test_empty_and_dual_submission_validation(self, user_client):
        import re

        page = user_client.get("/check").get_data(as_text=True)
        m = re.search(r'name="csrf_token" value="([^"]+)"', page)
        assert m
        token = m.group(1)

        empty_resp = user_client.post("/check", data={"csrf_token": token})
        assert empty_resp.status_code == 400
        assert "Please upload a document or paste references to continue." in empty_resp.get_data(as_text=True)

        dual_resp = user_client.post(
            "/check",
            data={
                "csrf_token": token,
                "references": "10.1038/nature12373",
                "document": (io.BytesIO(b"hello"), "refs.txt"),
            },
            content_type="multipart/form-data",
        )
        assert dual_resp.status_code == 400
        assert "Both a document and pasted references were provided" in dual_resp.get_data(as_text=True)

    def test_upload_route_redirects_to_unified_check(self, user_client):
        resp = user_client.get("/upload")
        assert resp.status_code in (301, 302)
        assert resp.headers["Location"].endswith("/check")

    def test_docx_validation_and_text_extraction(self):
        assert ".docx" in ALLOWED_EXTENSIONS

        dummy_text = "References\n[1] Smith et al. Machine Learning Integrity, 2023.\n[2] Doe et al. Deep Networks, 2022."
        docx_bytes = _make_dummy_docx(dummy_text)

        validated = validate(
            docx_bytes,
            filename="manuscript_test.docx",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            max_bytes=10 * 1024 * 1024,
        )
        assert validated.extension == ".docx"
        assert not validated.is_pdf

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
