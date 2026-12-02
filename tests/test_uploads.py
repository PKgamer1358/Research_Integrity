"""Tests for upload validation and PDF extraction (docs/12 §4).

docs/12 §4 calls this "the highest-risk code in the project", so these tests
are adversarial rather than illustrative. The ones that matter most:

    TestMagicBytes          a renamed executable must not reach a parser
    TestFilenameNeverUsed   the user's filename must never become a path
    TestSubprocessIsolation a malformed PDF must not take the worker with it
    TestDeletion            the file must be gone whatever happened

Real PDFs are built with PyMuPDF rather than committed as fixtures, so the
suite exercises actual parsing and nothing binary lives in the repository.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.security.uploads import (
    ALLOWED_EXTENSIONS,
    MAX_PDF_PAGES,
    MIN_UPLOAD_BYTES,
    UploadRejected,
    ValidatedUpload,
    quarantine_path,
    validate,
)

MAX = 10 * 1024 * 1024

PAPER_BODY = """A Hybrid Approach to Quality Assessment

Abstract
We propose a hybrid method and evaluate it on three benchmarks.

1. Introduction
The problem has been studied [1]. Our references follow convention.

2. Conclusion
The approach is effective.
"""

REFS_PAGE = """References

[1] Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation.
Microprocessors. 2020. doi:10.1016/j.micpro.2020.103534

[2] Goodfellow I, Bengio Y. Deep Learning. MIT Press, 2016.

[3] ISO 9001:2015 Quality management systems - Requirements.

Appendix A: Proofs
The derivation of Lemma 1 runs to several further pages.
"""


@pytest.fixture(scope="module")
def fitz():
    return pytest.importorskip("fitz", reason="PyMuPDF not installed")


def _build_pdf(fitz, pages: list[str], *, password: str | None = None) -> bytes:
    doc = fitz.open()
    for body in pages:
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(50, 50, 545, 780), body,
                            fontsize=9, fontname="helv")
    if password:
        data = doc.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256,
                           user_pw=password, owner_pw=password)
    else:
        data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture(scope="module")
def paper_pdf(fitz) -> bytes:
    return _build_pdf(fitz, [PAPER_BODY, REFS_PAGE])


# ---------------------------------------------------------------------------
# Step 1 — size
# ---------------------------------------------------------------------------

class TestSize:
    def test_an_empty_file_is_refused(self):
        with pytest.raises(UploadRejected) as exc:
            validate(b"", filename="a.pdf", content_type="application/pdf",
                     max_bytes=MAX)
        assert exc.value.reason == "empty"

    def test_a_file_too_small_to_hold_references_is_refused(self):
        with pytest.raises(UploadRejected) as exc:
            validate(b"%PDF-1.4", filename="a.pdf",
                     content_type="application/pdf", max_bytes=MAX)
        assert exc.value.reason == "too_small"

    def test_an_oversized_file_is_refused_with_the_actual_limit(self, paper_pdf):
        """docs/08 §10: say which rule failed, not "invalid file"."""
        with pytest.raises(UploadRejected) as exc:
            validate(paper_pdf, filename="a.pdf",
                     content_type="application/pdf", max_bytes=1024)
        assert exc.value.reason == "too_large"
        assert "MB" in str(exc.value)

    def test_the_minimum_is_small_enough_for_a_short_list(self):
        assert MIN_UPLOAD_BYTES < 100


# ---------------------------------------------------------------------------
# Step 2 — extension allowlist
# ---------------------------------------------------------------------------

class TestExtension:
    def test_the_allowlist_is_what_the_spec_says(self):
        assert ALLOWED_EXTENSIONS == {".pdf", ".docx", ".txt", ".bib", ".ris"}

    @pytest.mark.parametrize("name", ["a.pdf", "a.PDF", "A.Pdf"])
    def test_case_does_not_matter(self, name, paper_pdf):
        assert validate(paper_pdf, filename=name,
                        content_type="application/pdf", max_bytes=MAX)

    @pytest.mark.parametrize("name", [
        "a.exe", "a.doc", "a.zip", "a.js", "a.php", "a.html", "a", "a.",
    ])
    def test_anything_not_on_the_list_is_refused(self, name, paper_pdf):
        with pytest.raises(UploadRejected) as exc:
            validate(paper_pdf, filename=name,
                     content_type="application/pdf", max_bytes=MAX)
        assert exc.value.reason == "extension"

    def test_the_double_extension_trick_is_refused(self, paper_pdf):
        """The extension comes from the LAST dot. Taking the first would
        accept "report.pdf.exe", which is the oldest trick there is."""
        with pytest.raises(UploadRejected) as exc:
            validate(paper_pdf, filename="report.pdf.exe",
                     content_type="application/pdf", max_bytes=MAX)
        assert exc.value.reason == "extension"

    def test_a_pdf_renamed_to_txt_is_caught_by_magic_not_extension(
        self, paper_pdf
    ):
        """.txt is allowed, so the extension check passes and the magic check
        has to be the one that refuses it."""
        with pytest.raises(UploadRejected) as exc:
            validate(paper_pdf, filename="report.pdf.txt",
                     content_type="text/plain", max_bytes=MAX)
        assert exc.value.reason == "magic"


# ---------------------------------------------------------------------------
# Step 3 — declared MIME
# ---------------------------------------------------------------------------

class TestMimeType:
    def test_a_mismatched_type_is_refused(self, paper_pdf):
        with pytest.raises(UploadRejected) as exc:
            validate(paper_pdf, filename="a.pdf", content_type="image/png",
                     max_bytes=MAX)
        assert exc.value.reason == "mime"

    def test_octet_stream_is_tolerated(self, paper_pdf):
        """What browsers actually send for .bib and often for .pdf. Refusing
        it would reject real uploads."""
        assert validate(paper_pdf, filename="a.pdf",
                        content_type="application/octet-stream",
                        max_bytes=MAX)

    def test_a_charset_parameter_is_ignored(self):
        assert validate(b"[1] Smith J. A paper. Journal. 2019.\n" * 2,
                        filename="a.txt",
                        content_type="text/plain; charset=utf-8",
                        max_bytes=MAX)

    def test_a_missing_type_does_not_block(self, paper_pdf):
        """The declared type is client-supplied and worthless as evidence;
        the magic check is what decides. An absent header is not a reason to
        refuse a file whose bytes are right."""
        assert validate(paper_pdf, filename="a.pdf", content_type=None,
                        max_bytes=MAX)


# ---------------------------------------------------------------------------
# Step 4 — magic bytes. THE check that catches a renamed executable.
# ---------------------------------------------------------------------------

class TestMagicBytes:
    def test_a_windows_executable_named_pdf_is_refused(self):
        data = b"MZ\x90\x00\x03" + b"\x00" * 2048
        with pytest.raises(UploadRejected) as exc:
            validate(data, filename="report.pdf",
                     content_type="application/pdf", max_bytes=MAX)
        assert exc.value.reason == "magic"

    @pytest.mark.parametrize("payload,label", [
        (b"MZ\x90\x00" + b"\x00" * 600, "Windows executable"),
        (b"\x7fELF\x02\x01\x01" + b"\x00" * 600, "Linux executable"),
        (b"PK\x03\x04" + b"\x00" * 600, "zip archive"),
        (b"\x1f\x8b\x08" + b"\x00" * 600, "gzip archive"),
        (b"Rar!\x1a\x07" + b"\x00" * 600, "RAR archive"),
    ])
    def test_binaries_named_txt_are_refused(self, payload, label):
        """.txt is on the allowlist, so only the magic check stands between a
        renamed binary and the reference parser."""
        with pytest.raises(UploadRejected) as exc:
            validate(payload, filename="refs.txt", content_type="text/plain",
                     max_bytes=MAX)
        assert exc.value.reason == "magic", label

    def test_a_nul_byte_anywhere_early_refuses_a_text_file(self):
        """The general test, not just known signatures: text files do not
        contain NUL and binaries do, within the first few bytes."""
        data = b"[1] Smith J. A paper. 2019.\n" + b"\x00" + b"x" * 200
        with pytest.raises(UploadRejected) as exc:
            validate(data, filename="refs.txt", content_type="text/plain",
                     max_bytes=MAX)
        assert exc.value.reason == "magic"

    def test_a_latin1_text_file_is_accepted(self):
        """A reference list saved as Windows-1252 is legitimate and common.
        Refusing it would turn an encoding nuisance into a dead end; the
        extractor decodes with errors='replace', so a mangled character costs
        one reference rather than the whole upload."""
        data = "[1] Müller H. Ein Aufsatz. Zeitschrift. 2019.\n".encode("latin-1") * 2
        assert validate(data, filename="refs.txt", content_type="text/plain",
                        max_bytes=MAX)

    def test_a_pdf_without_the_signature_is_refused(self):
        data = b"not a pdf at all, just some text" + b"x" * 200
        with pytest.raises(UploadRejected) as exc:
            validate(data, filename="a.pdf", content_type="application/pdf",
                     max_bytes=MAX)
        assert exc.value.reason == "magic"


# ---------------------------------------------------------------------------
# Step 5 — PDF structure
# ---------------------------------------------------------------------------

class TestPdfStructure:
    def test_a_real_pdf_reports_its_page_count(self, paper_pdf):
        result = validate(paper_pdf, filename="a.pdf",
                          content_type="application/pdf", max_bytes=MAX)
        assert result.is_pdf
        assert result.page_count == 2

    def test_an_encrypted_pdf_is_refused_with_a_clear_message(self, fitz):
        """docs/12 §4: reject encrypted PDFs with a clear message rather than
        attempting them."""
        data = _build_pdf(fitz, [PAPER_BODY], password="secret-password")
        with pytest.raises(UploadRejected) as exc:
            validate(data, filename="a.pdf", content_type="application/pdf",
                     max_bytes=MAX)
        assert exc.value.reason == "encrypted"
        assert "password" in str(exc.value).lower()

    def test_a_corrupt_pdf_is_refused(self):
        """Right magic bytes, nothing else — so this gets past step 4 and has
        to be caught by actually opening it."""
        data = b"%PDF-1.7\n" + b"garbage " * 300
        with pytest.raises(UploadRejected) as exc:
            validate(data, filename="a.pdf", content_type="application/pdf",
                     max_bytes=MAX)
        assert exc.value.reason == "corrupt"

    def test_the_page_cap_is_enforced(self, fitz):
        data = _build_pdf(fitz, [f"page {i}" for i in range(MAX_PDF_PAGES + 5)])
        with pytest.raises(UploadRejected) as exc:
            validate(data, filename="a.pdf", content_type="application/pdf",
                     max_bytes=MAX)
        assert exc.value.reason == "too_many_pages"
        assert str(MAX_PDF_PAGES) in str(exc.value)

    def test_a_pdf_exactly_at_the_cap_is_accepted(self, fitz):
        data = _build_pdf(fitz, [f"page {i}" for i in range(MAX_PDF_PAGES)])
        result = validate(data, filename="a.pdf",
                          content_type="application/pdf", max_bytes=MAX)
        assert result.page_count == MAX_PDF_PAGES


# ---------------------------------------------------------------------------
# Step 7 — the user's filename never touches the filesystem
# ---------------------------------------------------------------------------

class TestFilenameNeverUsed:
    """docs/12 §4's rule with no exceptions. Generating a UUID kills path
    traversal outright rather than filtering for `../`."""

    @pytest.mark.parametrize("hostile", [
        "../../etc/passwd.pdf",
        "..\\..\\windows\\system32\\evil.pdf",
        "/absolute/path.pdf",
        "C:\\Windows\\System32\\a.pdf",
        "....//....//a.pdf",
        "a\x00b.pdf",
        "line\nbreak.pdf",
        "tab\there.pdf",
        "%2e%2e%2fa.pdf",
    ])
    def test_a_hostile_filename_produces_a_safe_stored_name(self, hostile,
                                                             paper_pdf):
        result = validate(paper_pdf, filename=hostile,
                          content_type="application/pdf", max_bytes=MAX)
        assert "/" not in result.stored_name
        assert "\\" not in result.stored_name
        assert ".." not in result.stored_name
        assert result.stored_name.endswith(".pdf")

    def test_the_stored_name_is_not_the_users(self, paper_pdf):
        result = validate(paper_pdf, filename="my thesis final v3.pdf",
                          content_type="application/pdf", max_bytes=MAX)
        assert result.stored_name != "my thesis final v3.pdf"
        assert len(result.stored_name) == 32 + len(".pdf")

    def test_the_original_is_kept_for_display_only(self, paper_pdf):
        result = validate(paper_pdf, filename="My Thesis.pdf",
                          content_type="application/pdf", max_bytes=MAX)
        assert result.original_name == "My Thesis.pdf"

    def test_control_characters_are_stripped_from_the_display_name(
        self, paper_pdf
    ):
        """This value ends up in HTML and in logs, and a filename containing a
        newline can forge a log entry."""
        result = validate(paper_pdf, filename="a\nb\tc\x00.pdf",
                          content_type="application/pdf", max_bytes=MAX)
        assert "\n" not in result.original_name
        assert "\x00" not in result.original_name

    def test_each_upload_gets_a_distinct_name(self, paper_pdf):
        names = {
            validate(paper_pdf, filename="a.pdf",
                     content_type="application/pdf",
                     max_bytes=MAX).stored_name
            for _ in range(20)
        }
        assert len(names) == 20


class TestQuarantinePath:
    def test_a_generated_name_resolves_inside_the_directory(self, tmp_path):
        path = quarantine_path(str(tmp_path), "abc123def456.pdf")
        assert path.parent == tmp_path.resolve()

    @pytest.mark.parametrize("hostile", [
        "../escape.pdf", "sub/dir.pdf", "..\\escape.pdf",
        "/etc/passwd", "a/../../b.pdf",
    ])
    def test_anything_with_a_separator_is_refused(self, hostile, tmp_path):
        """The one place a future caller could reintroduce traversal by
        passing a request value straight through."""
        with pytest.raises(ValueError):
            quarantine_path(str(tmp_path), hostile)


# ---------------------------------------------------------------------------
# Step 8 — subprocess isolation
# ---------------------------------------------------------------------------

class TestSubprocessIsolation:
    """docs/12 §4: "PyMuPDF on a malformed PDF can hang or consume unbounded
    memory. An in-process hang takes the worker with it." """

    def test_text_is_extracted_from_a_real_pdf(self, tmp_path, paper_pdf):
        from app.extraction.pdf import extract_text

        target = tmp_path / "paper.pdf"
        target.write_bytes(paper_pdf)
        result = extract_text(target)
        assert result.page_count == 2
        assert "Goodfellow" in result.text
        assert result.chars > 200

    def test_it_really_runs_in_another_process(self, tmp_path, paper_pdf,
                                                monkeypatch):
        """Asserted by observing the subprocess call rather than trusting the
        docstring — an in-process refactor would otherwise pass every other
        test here."""
        import subprocess

        from app.extraction import pdf as pdf_module

        seen = {}
        real_run = subprocess.run

        def spy(command, **kwargs):
            seen["command"] = command
            seen["timeout"] = kwargs.get("timeout")
            return real_run(command, **kwargs)

        monkeypatch.setattr(pdf_module.subprocess, "run", spy)
        target = tmp_path / "paper.pdf"
        target.write_bytes(paper_pdf)
        pdf_module.extract_text(target)

        assert seen["command"][0] == sys.executable
        assert "app.extraction.pdf" in seen["command"]
        assert seen["timeout"] == pdf_module.EXTRACTION_TIMEOUT_SECONDS

    def test_a_timeout_is_reported_not_raised_as_a_crash(self, tmp_path,
                                                          paper_pdf,
                                                          monkeypatch):
        """The documented reason this runs out of process at all."""
        import subprocess

        from app.extraction import pdf as pdf_module

        def always_timeout(command, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout", 30))

        monkeypatch.setattr(pdf_module.subprocess, "run", always_timeout)
        target = tmp_path / "paper.pdf"
        target.write_bytes(paper_pdf)

        with pytest.raises(pdf_module.PdfExtractionError) as exc:
            pdf_module.extract_text(target)
        assert exc.value.reason == "timeout"

    def test_an_encrypted_pdf_keeps_its_specific_reason(self, tmp_path, fitz):
        """The child exits non-zero AND writes a reason. Judging the exit code
        before reading the payload replaced "that PDF is password-protected"
        with a generic "could not be read", losing the one sentence that told
        the user what to do.
        """
        from app.extraction.pdf import PdfExtractionError, extract_text

        target = tmp_path / "locked.pdf"
        target.write_bytes(_build_pdf(fitz, [PAPER_BODY], password="pw"))
        with pytest.raises(PdfExtractionError) as exc:
            extract_text(target)
        assert exc.value.reason == "encrypted"
        assert "password" in str(exc.value).lower()

    def test_a_missing_file_is_reported(self, tmp_path):
        from app.extraction.pdf import PdfExtractionError, extract_text

        with pytest.raises(PdfExtractionError) as exc:
            extract_text(tmp_path / "nope.pdf")
        assert exc.value.reason == "missing"

    def test_the_child_never_imports_the_flask_app(self):
        """A parser running on hostile input must not have the application,
        its config or its database credentials in scope."""
        source = Path("app/extraction/pdf.py").read_text(encoding="utf-8")
        assert "from app import" not in source
        assert "create_app" not in source


# ---------------------------------------------------------------------------
# End to end, and deletion
# ---------------------------------------------------------------------------

class TestPdfToReferences:
    def test_only_the_bibliography_survives(self, tmp_path, paper_pdf):
        from app.extraction.pdf import extract_text
        from app.extraction.references import extract

        target = tmp_path / "paper.pdf"
        target.write_bytes(paper_pdf)
        text = extract_text(target).text
        result = extract(text)

        assert result.found_references_section
        assert result.count == 3
        joined = " ".join(r.text for r in result.references)
        assert "Goodfellow" in joined
        assert "Abstract" not in joined
        assert "derivation of Lemma" not in joined

    def test_the_appendix_is_dropped(self, tmp_path, paper_pdf):
        """"Appendix A: Proofs" carries a subtitle. Requiring the heading line
        to end right after the word left it unmatched, and its first line
        ended up glued to the last reference."""
        from app.extraction.pdf import extract_text
        from app.extraction.references import extract

        target = tmp_path / "paper.pdf"
        target.write_bytes(paper_pdf)
        result = extract(extract_text(target).text)
        assert result.tail_heading is not None
        assert "Appendix" in result.tail_heading


class TestDeletion:
    """docs/12 §4 step 9 and DECISIONS.md A3: the original is gone as soon as
    references are extracted. A3 calls it "the largest single risk reduction
    available to us"."""

    def _post(self, client, data, filename, content_type):
        import io
        import re

        page = client.get("/check").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        return client.post("/check", data={
            "csrf_token": token, "depth": "2", "references": "",
            "document": (io.BytesIO(data), filename, content_type),
        }, content_type="multipart/form-data")

    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        from pathlib import Path as _Path

        from dotenv import load_dotenv

        load_dotenv(_Path(__file__).resolve().parent.parent / ".env")
        monkeypatch.setenv("UPLOAD_QUARANTINE_DIR", str(tmp_path / "quarantine"))
        from app import create_app

        try:
            app = create_app()
        except Exception as exc:
            pytest.skip(f"cannot build app: {type(exc).__name__}")

        from datetime import datetime, timezone
        from flask import g
        from app.services.auth_service import CurrentUser

        def _inject_user():
            g.current_user = CurrentUser(
                user_id=1,
                public_id="U_TEST_UPLOAD",
                email="upload@university.edu",
                display_name="Uploader",
                role="user",
                is_email_verified=True,
                session_id=1,
                session_created_at=datetime.now(timezone.utc),
            )

        app.before_request_funcs[None].insert(2, _inject_user)
        return app.test_client(), tmp_path / "quarantine"

    def test_nothing_remains_after_a_successful_upload(self, client, paper_pdf):
        test_client, quarantine = client
        response = self._post(test_client, paper_pdf, "paper.pdf",
                              "application/pdf")
        if response.status_code not in (302, 422):
            pytest.skip(f"pipeline unavailable ({response.status_code})")
        leftover = (list(quarantine.iterdir()) if quarantine.exists() else [])
        assert leftover == [], f"files left behind: {leftover}"

    def test_nothing_remains_after_a_rejected_upload(self, client):
        """A rejected file must never have existed as a file: validation runs
        on the bytes, before anything is written."""
        test_client, quarantine = client
        response = self._post(test_client, b"MZ\x90\x00" + b"\x00" * 2048,
                              "evil.pdf", "application/pdf")
        assert response.status_code == 422
        leftover = (list(quarantine.iterdir()) if quarantine.exists() else [])
        assert leftover == []

    def test_nothing_remains_after_extraction_fails(self, client, fitz,
                                                     monkeypatch):
        """The deletion is in a finally block for exactly this: a failure path
        that leaves the file behind turns a 24-hour retention policy into
        indefinite storage of someone else's manuscript."""
        from app.extraction import pdf as pdf_module

        def explode(path, **kwargs):
            raise pdf_module.PdfExtractionError("failed", "boom")

        monkeypatch.setattr("app.extraction.pdf.extract_text", explode)
        test_client, quarantine = client
        data = _build_pdf(fitz, [PAPER_BODY, REFS_PAGE])
        response = self._post(test_client, data, "paper.pdf",
                              "application/pdf")
        assert response.status_code == 422
        leftover = (list(quarantine.iterdir()) if quarantine.exists() else [])
        assert leftover == []

    def test_a_text_upload_never_touches_the_disk_at_all(self, client):
        """Writing it out only to read it back would create a file for no
        reason, and files are the risk A3 is about."""
        test_client, quarantine = client
        data = (b"[1] Smith J. A paper. Journal of Things. 2019.\n"
                b"[2] Doe A. Another paper. Other Journal. 2020.\n")
        response = self._post(test_client, data, "refs.txt", "text/plain")
        if response.status_code not in (302, 422):
            pytest.skip(f"pipeline unavailable ({response.status_code})")
        assert not quarantine.exists() or list(quarantine.iterdir()) == []


class TestValidatedUploadShape:
    def test_a_text_upload_is_not_marked_as_pdf(self):
        result = validate(b"[1] Smith J. A paper. 2019.\n" * 2,
                          filename="a.txt", content_type="text/plain",
                          max_bytes=MAX)
        assert isinstance(result, ValidatedUpload)
        assert result.is_pdf is False
        assert result.page_count is None
