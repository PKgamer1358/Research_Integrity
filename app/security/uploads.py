"""Upload validation (docs/12 §4 — the highest-risk code in the project).

docs/12 §4 prescribes an ORDER, and the order is the design: each step must
pass before the next runs, so a file is never opened by a parser that has not
first been confirmed to be the type it claims. This module implements steps
1-5 and 7; step 6 (ClamAV) is out of scope per DECISIONS.md S3, and step 8
(subprocess extraction) lives in app/extraction/pdf.py.

    1. SIZE      re-checked here even though Flask's MAX_CONTENT_LENGTH
                 already rejects, because a caller may hand us bytes that
                 never went through Flask
    2. EXTENSION allowlist only, never a blocklist
    3. MIME      the declared Content-Type must agree with the extension
    4. MAGIC     the real bytes must confirm the type. THIS is the check that
                 catches a renamed executable; the other three do not
    5. STRUCTURE page count, opens cleanly, not encrypted
    7. STORE     a generated UUID name, never the user's

WHY THE MAGIC CHECK IS HAND-WRITTEN rather than python-magic. docs/12 §4
names python-magic, but it is a binding over libmagic and on Windows the
import succeeds while the DLL is missing — which fails at runtime, on the
demo machine, with the check silently unavailable. The allowlist here is four
formats, one of which (PDF) has a fixed five-byte signature and three of
which are plain text. That is a signature comparison, not a heuristic, and
docs/12 §4's "never write your own malware detection heuristics" is about
exactly the opposite thing: inventing behavioural rules to guess whether a
file is hostile. Recorded in DECISIONS.md S3 alongside the ClamAV decision.

THE USER'S FILENAME NEVER TOUCHES THE FILESYSTEM. Not sanitised, not
escaped — not used. docs/12 §4 calls this the rule with no exceptions, and it
kills path traversal outright rather than filtering for `../`.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# docs/12 §4 step 2. An allowlist: anything not named here is refused, so a
# format nobody considered cannot arrive by default.
ALLOWED_EXTENSIONS = frozenset({".pdf", ".docx", ".txt", ".bib", ".ris"})

# docs/12 §4 step 3. Several of these are what browsers actually send, which
# is not always what the standard says — a .bib from Chrome arrives as
# application/octet-stream, so refusing anything but text/x-bibtex would
# reject every real upload.
ALLOWED_MIME_TYPES = {
    ".pdf": frozenset({"application/pdf", "application/x-pdf",
                       "application/octet-stream"}),
    ".docx": frozenset({
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/zip",
        "application/x-zip-compressed",
        "application/octet-stream",
    }),
    ".txt": frozenset({"text/plain", "application/octet-stream"}),
    ".bib": frozenset({"text/plain", "text/x-bibtex", "application/x-bibtex",
                       "application/octet-stream"}),
    ".ris": frozenset({"text/plain", "application/x-research-info-systems",
                       "application/octet-stream"}),
}

# docs/12 §4 step 4.
PDF_MAGIC = b"%PDF-"

# How much of the file to read for the magic check. The PDF signature is at
# byte 0; the text check needs enough to be meaningful without loading a
# 10 MB file into memory twice.
MAGIC_SAMPLE_BYTES = 8192

# docs/12 §4 step 5.
MAX_PDF_PAGES = 100

# A file this small cannot hold a reference list, and an empty upload is
# almost always a failed drag-and-drop rather than an attack.
MIN_UPLOAD_BYTES = 32


class UploadRejected(ValueError):
    """An upload failed validation.

    `reason` is a short machine code for logging and metrics; str() is the
    user-facing message. docs/08 §10 wants "say which rule failed
    (size/type), not 'invalid file'", so every message below names the actual
    problem — while deliberately saying nothing about internals (docs/12 §8).
    """

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ValidatedUpload:
    """An upload that has passed every check, ready to be stored."""

    extension: str
    size_bytes: int
    original_name: str          # for DISPLAY only; never used as a path
    stored_name: str            # generated; this is the only name on disk
    page_count: int | None = None
    is_pdf: bool = False


def _display_name(raw: str | None) -> str:
    """The user's filename, reduced to something safe to render.

    Stored in the database as a string so a user can recognise which file
    they uploaded, and NEVER used to build a path. Path separators and
    control characters are stripped anyway, because this value ends up in
    HTML and in logs, and a filename containing a newline can forge a log
    entry.
    """
    name = (raw or "").strip()
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    return name[:255] or "(unnamed)"


def _extension_of(name: str) -> str:
    """The extension, lower-cased, from the LAST dot only.

    "report.pdf.exe" therefore yields ".exe" and is refused. Taking the first
    extension would accept it — which is the oldest double-extension trick
    there is.
    """
    suffix = Path(_display_name(name)).suffix.lower()
    return suffix


def validate(data: bytes, *, filename: str, content_type: str | None,
             max_bytes: int) -> ValidatedUpload:
    """Run every check in docs/12 §4's order. Raises UploadRejected.

    Takes the bytes rather than a path on purpose: nothing is written to disk
    until it has passed, so a rejected file never exists as a file.
    """
    original = _display_name(filename)

    # -- 1. SIZE ---------------------------------------------------------
    size = len(data)
    if size == 0:
        raise UploadRejected("empty", "That file is empty.")
    if size < MIN_UPLOAD_BYTES:
        raise UploadRejected(
            "too_small",
            "That file is too small to contain a reference list.")
    if size > max_bytes:
        raise UploadRejected(
            "too_large",
            f"That file is {size / 1048576:.1f} MB. The limit is "
            f"{max_bytes / 1048576:.0f} MB.")

    # -- 2. EXTENSION ----------------------------------------------------
    extension = _extension_of(filename)
    if extension not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise UploadRejected(
            "extension",
            f"{extension or 'That file type'} is not accepted. "
            f"Allowed: {allowed}.")

    # -- 3. MIME ---------------------------------------------------------
    declared = (content_type or "").split(";")[0].strip().lower()
    permitted = ALLOWED_MIME_TYPES[extension]
    if declared and declared not in permitted:
        # The declared type is client-supplied and therefore worthless as
        # evidence, which is why this is a cheap consistency check and the
        # magic test below is the one that decides.
        raise UploadRejected(
            "mime",
            f"The file claims to be {declared}, which does not match a "
            f"{extension} file.")

    # -- 4. MAGIC — the check that catches a renamed executable ----------
    sample = data[:MAGIC_SAMPLE_BYTES]
    if extension == ".pdf":
        if not data.startswith(PDF_MAGIC):
            raise UploadRejected(
                "magic",
                "That file is named .pdf but its contents are not a PDF.")
    elif extension == ".docx":
        if not (data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06") or data.startswith(b"PK\x07\x08")):
            raise UploadRejected(
                "magic",
                "That file is named .docx but its contents are not a valid Word archive.")
        _validate_docx_structure(data)
    else:
        _reject_if_not_text(sample, extension)

    # -- 5. STRUCTURE ----------------------------------------------------
    page_count = None
    if extension == ".pdf":
        page_count = _validate_pdf_structure(data)

    # -- 7. STORE (the name only; the caller writes the bytes) -----------
    return ValidatedUpload(
        extension=extension,
        size_bytes=size,
        original_name=original,
        stored_name=f"{uuid.uuid4().hex}{extension}",
        page_count=page_count,
        is_pdf=extension == ".pdf",
    )


def _validate_docx_structure(data: bytes) -> None:
    """Ensure a .docx upload is a readable ZIP archive containing document.xml."""
    import io
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            if "word/document.xml" not in names:
                raise UploadRejected("corrupt", "That file is not a valid Word document (missing document.xml).")
    except zipfile.BadZipFile as exc:
        raise UploadRejected("corrupt", "That Word document is damaged or not a valid archive.") from exc



def _reject_if_not_text(sample: bytes, extension: str) -> None:
    """Confirm a .txt/.bib/.ris upload really is text.

    A NUL byte is the test. Text files do not contain one; executables,
    archives and images do, within the first few bytes. This is what stops
    `payload.exe` renamed to `references.txt` reaching the parser.

    Decoding is attempted after that, and a failure is NOT fatal: a reference
    list saved as Latin-1 or Windows-1252 is legitimate and common, and
    rejecting it would turn an encoding nuisance into a dead end. The
    extractor decodes with errors='replace', so a mangled character costs one
    reference rather than the whole upload.
    """
    if b"\x00" in sample:
        raise UploadRejected(
            "magic",
            f"That file is named {extension} but contains binary data, so it "
            "is not a text file.")

    # Reject the common container signatures outright. These are text-free
    # formats that could in principle avoid a NUL inside the first bytes.
    for signature, label in (
        (b"PK\x03\x04", "a zip archive"),
        (b"MZ", "a Windows executable"),
        (b"\x7fELF", "a Linux executable"),
        (b"\x1f\x8b", "a gzip archive"),
        (b"Rar!", "a RAR archive"),
        (b"%PDF-", "a PDF"),
    ):
        if sample.startswith(signature):
            raise UploadRejected(
                "magic",
                f"That file is named {extension} but looks like {label}.")


def _validate_pdf_structure(data: bytes) -> int:
    """docs/12 §4 step 5: opens cleanly, not encrypted, page count in range.

    Runs IN PROCESS, which is a deliberate and bounded exception to the
    subprocess rule. Opening a PDF parses its cross-reference table and page
    tree only — it does not render, decompress image streams or execute
    anything, and PyMuPDF raises rather than hanging on a malformed table.
    The expensive, genuinely dangerous part is text extraction, and that runs
    in a subprocess with a timeout (app/extraction/pdf.py).

    Doing the structure check here rather than in the subprocess means an
    encrypted or 500-page PDF is refused in milliseconds with a clear
    message, instead of costing a process spawn to find out.
    """
    try:
        import fitz
    except ImportError as exc:
        # Not a validation failure: our dependency is missing. Reported as
        # such rather than as "your file is bad", which would blame the user
        # for our deployment.
        raise UploadRejected(
            "unavailable",
            "PDF support is not available on this server right now. "
            "Paste the references instead.") from exc

    try:
        document = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        logger.info("PDF rejected at open: %s", type(exc).__name__)
        raise UploadRejected(
            "corrupt",
            "That PDF could not be opened. It may be damaged or incomplete."
        ) from exc

    try:
        # docs/12 §4: reject encrypted PDFs with a clear message rather than
        # attempting them. needs_pass means a password is required; is_encrypted
        # can also be true for a PDF with an owner password only, which opens
        # fine and is allowed.
        if document.needs_pass:
            raise UploadRejected(
                "encrypted",
                "That PDF is password-protected. Remove the password, or "
                "paste the references instead.")

        pages = document.page_count
        if pages <= 0:
            raise UploadRejected(
                "corrupt", "That PDF contains no pages.")
        if pages > MAX_PDF_PAGES:
            raise UploadRejected(
                "too_many_pages",
                f"That PDF has {pages} pages; the limit is "
                f"{MAX_PDF_PAGES}. Upload only the pages containing your "
                "references, or paste them instead.")
        return pages
    finally:
        document.close()


def quarantine_path(directory: str, stored_name: str) -> Path:
    """Where a validated upload is written.

    `stored_name` comes from validate() and is a UUID plus an allowlisted
    extension, so there is no user input in this path at all. The assertion
    is not defensive padding — it is the one place a future caller could
    reintroduce path traversal by passing a name through from a request, and
    it costs nothing to make that impossible rather than merely unlikely.
    """
    if "/" in stored_name or "\\" in stored_name or ".." in stored_name:
        raise ValueError("stored_name must be a generated bare filename")

    base = Path(directory).resolve()
    target = (base / stored_name).resolve()
    if base not in target.parents:
        raise ValueError("resolved upload path escaped the quarantine dir")
    return target
