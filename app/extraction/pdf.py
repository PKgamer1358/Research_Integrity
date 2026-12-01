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

        for page in document:
            try:
                # "text" mode, not "blocks" or "html": the reference splitter
                # wants plain lines, and the richer modes add markup that
                # would have to be stripped again.
                page_text = page.get_text("text") or ""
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
