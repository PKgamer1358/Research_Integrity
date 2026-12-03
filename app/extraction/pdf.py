"""PDF text extraction in a subprocess (docs/12 §4 step 8).

docs/12 §4 is explicit about why this is not an in-process call:

    "PyMuPDF on a malformed PDF can hang or consume unbounded memory. An
    in-process hang takes the worker with it."

So extraction runs as a child process with a hard timeout. The parent gets
text or an error; it cannot get stuck. A 30-second ceiling on a document
whose page count is already capped at 100 is generous — a normal paper
extracts in well under a second — so a timeout is strong evidence the file is
hostile or broken rather than merely large.

The child is this same module run with `-m`, which keeps the extraction code
in one file instead of a sibling script that could drift from its caller. It
reads the PDF from a path given on argv, writes text to stdout and nothing
else, and never imports the Flask app.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# docs/12 §4 step 8.
EXTRACTION_TIMEOUT_SECONDS = 30

# A hard ceiling on what the child may return. A PDF that yields more than
# this is not a paper, and the parent would otherwise hold it all in memory
# before the reference splitter ever ran.
MAX_EXTRACTED_CHARS = 4 * 1024 * 1024

# Pages are read in order and extraction stops once the cap is reached, so a
# pathological page cannot grow the output without bound.
MAX_CHARS_PER_PAGE = 200_000


class PdfExtractionError(RuntimeError):
    """Extraction failed. str() is safe to show a user."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class PdfText:
    text: str
    page_count: int
    chars: int
    truncated: bool = False


# ---------------------------------------------------------------------------
# Parent side
# ---------------------------------------------------------------------------

def extract_text(path: Path | str, *,
                 timeout: int = EXTRACTION_TIMEOUT_SECONDS) -> PdfText:
    """Extract text from a PDF in a child process.

    Raises PdfExtractionError on timeout, crash, or malformed output.
    """
    target = Path(path)
    if not target.is_file():
        raise PdfExtractionError("missing", "The uploaded file is no longer available.")

    command = [sys.executable, "-m", "app.extraction.pdf", str(target)]

    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout,
            # No shell, argv as a list: the path is generated (a UUID) and
            # never user-supplied, but passing it through a shell would make
            # that a single edit away from command injection.
            shell=False,
            # The child needs no stdin and should not inherit one; a parser
            # waiting on stdin is a hang the timeout would have to catch.
            stdin=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent.parent),
        )
    except subprocess.TimeoutExpired:
        # The documented reason this runs out of process at all.
        logger.warning("PDF extraction timed out after %ss", timeout)
        raise PdfExtractionError(
            "timeout",
            "That PDF took too long to read. It may be unusually complex or "
            "damaged. Paste the references instead.")
    except OSError as exc:
        logger.error("could not start the PDF extractor: %s", exc)
        raise PdfExtractionError(
            "unavailable",
            "PDF support is not available on this server right now.") from exc

    # THE PAYLOAD IS READ BEFORE THE EXIT CODE IS JUDGED. The child exits 1
    # for a known, explainable failure — an encrypted PDF, a corrupt one —
    # and writes the reason to stdout. Testing returncode first threw that
    # away and replaced "That PDF is password-protected" with a generic
    # "could not be read", so the user lost the one sentence that told them
    # what to do.
    payload = None
    if completed.stdout:
        try:
            payload = json.loads(completed.stdout.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError):
            payload = None

    if payload is None:
        detail = (completed.stderr or b"").decode("utf-8", "replace")[:300]
        # Logged, never shown: docs/12 §8 on not leaking implementation
        # detail, and a parser traceback can quote file contents.
        logger.warning("PDF extractor exited %s with no usable output: %s",
                       completed.returncode, detail)
        raise PdfExtractionError(
            "failed", "That PDF could not be read. Paste the references instead.")

    if not payload.get("ok"):
        raise PdfExtractionError(
            payload.get("reason", "failed"),
            payload.get("message", "That PDF could not be read."))

    return PdfText(
        text=payload.get("text", ""),
        page_count=int(payload.get("page_count") or 0),
        chars=int(payload.get("chars") or 0),
        truncated=bool(payload.get("truncated")),
    )


# ---------------------------------------------------------------------------
# Child side
# ---------------------------------------------------------------------------

def _extract_in_child(path: str) -> dict:
    """Read the PDF and return a JSON-able result. Runs in the child only."""
    try:
        import fitz
    except ImportError:
        return {"ok": False, "reason": "unavailable",
                "message": "PDF support is not installed."}

    try:
        document = fitz.open(path)
    except Exception as exc:
        return {"ok": False, "reason": "corrupt",
                "message": "That PDF could not be opened.",
                "detail": type(exc).__name__}

    try:
        if document.needs_pass:
            return {"ok": False, "reason": "encrypted",
                    "message": "That PDF is password-protected."}

        chunks: list[str] = []
        total = 0
        truncated = False

        import re as _re

        _BOILERPLATE_LINE_RE = _re.compile(
            r"(?:Authorized\s+licensed\s+use\s+limited\s+to:"
            r"|Downloaded\s+(?:on|from)\s+.*?(?:IEEE\s+Xplore|ACM\s+Digital\s+Library|ScienceDirect|SpringerLink)"
            r"|Restrictions\s+apply\."
            r"|Personal\s+use\s+is\s+permitted,\s+but\s+republication)",
            _re.IGNORECASE,
        )
        _RUNNING_HEADER_RE = _re.compile(
            r"^\s*[A-Z][A-Z\s\-']{1,30}\s+et\s+al\.:\s+[A-Z0-9\s:,\-']+\s+\d{1,4}\s*$"
        )

        def _strip_boilerplate(txt: str) -> str:
            lines = []
            for ln in txt.splitlines():
                if _BOILERPLATE_LINE_RE.search(ln) or _RUNNING_HEADER_RE.match(ln):
                    continue
                lines.append(ln)
            return "\n".join(lines).strip()

        def _extract_page_text(page) -> str:
            """Extract page text, sorting two-column layouts left-column-first."""
            blocks = page.get_text("blocks") or []
            text_blocks = []
            for b in blocks:
                if len(b) >= 7 and b[6] == 0 and (b[4] or "").strip():
                    cleaned_b = _strip_boilerplate(b[4].replace("\xa0", " "))
                    if cleaned_b:
                        text_blocks.append((b[0], b[1], b[2], b[3], cleaned_b, b[5], b[6]))
            if not text_blocks:
                return _strip_boilerplate(page.get_text("text") or "")

            page_width = float(page.rect.width or 0.0)
            if page_width > 0 and len(text_blocks) >= 4:
                mid = page_width * 0.48
                left = [b for b in text_blocks if b[2] <= mid + 18.0]
                right = [b for b in text_blocks if b[0] >= mid - 18.0]
                spanning = [b for b in text_blocks if b not in left and b not in right]
                # Only treat as two-column if both columns have multiple blocks and
                # most blocks don't span the center gutter.
                if len(left) >= 2 and len(right) >= 2 and len(spanning) <= max(2, len(text_blocks) // 3):
                    spanning.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
                    left.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
                    right.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
                    # Top spanning blocks (title/abstract/headers) before columns, bottom spanning after
                    top_span = [b for b in spanning if b[1] < left[0][1]]
                    bot_span = [b for b in spanning if b[1] >= left[0][1]]
                    ordered = top_span + left + right + bot_span
                    return "\n".join(b[4].strip() for b in ordered)

            text_blocks.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
            return "\n".join(b[4].strip() for b in text_blocks)

        for page in document:
            try:
                page_text = _extract_page_text(page)
            except Exception:
                # One unreadable page must not lose the other ninety-nine —
                # a damaged image stream mid-document is common and the
                # references are usually at the end.
                continue

            if len(page_text) > MAX_CHARS_PER_PAGE:
                page_text = page_text[:MAX_CHARS_PER_PAGE]
                truncated = True

            chunks.append(page_text)
            total += len(page_text)
            if total >= MAX_EXTRACTED_CHARS:
                truncated = True
                break

        text = "\n".join(chunks)[:MAX_EXTRACTED_CHARS]
        return {
            "ok": True,
            "text": text,
            "page_count": document.page_count,
            "chars": len(text),
            "truncated": truncated,
        }
    finally:
        document.close()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(json.dumps({"ok": False, "reason": "usage",
                          "message": "one path argument is required"}))
        return 2

    result = _extract_in_child(argv[1])
    # ensure_ascii so the parent's decode cannot be affected by whatever
    # encoding the page text carried.
    sys.stdout.write(json.dumps(result, ensure_ascii=True))
    sys.stdout.flush()
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
