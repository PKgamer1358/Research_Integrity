"""Type-specific verification for non-journal references (Website, Dataset, Book, Standard, Thesis, Patent, Software).

Keeps verification dimensions strictly separated:
- Websites are checked for URL validity, HTTP reachability, page title, and
  organization/domain — NEVER sent through scholarly retraction matching.
- Retraction Verification and Journal Indexing are explicitly marked
  NOT_APPLICABLE for non-article types.
- Website reachability never implies content trustworthiness.
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import requests

from app.extraction.classifier import ClassificationResult, ReferenceCategory
from app.matching.doi import arxiv_to_doi, extract_identifiers, first_doi

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_ISBN_RE = re.compile(
    r"\bISBN(?:-1[03])?[:\s]*((?:97[89][-\s]?)?(?:\d[-\s]?){9}[\dX])\b",
    re.IGNORECASE,
)
_STD_ID_RE = re.compile(
    r"\b((?:ISO(?:/IEC)?|IEC|IEEE\s+Std\.?|ASTM|BS\s+EN|DIN|RFC|ANSI|ITU-[TR]|W3C)[\s:\-]*[A-Z0-9.\-/]+)",
    re.IGNORECASE,
)
_PATENT_ID_RE = re.compile(
    r"\b((?:U\.?S\.?\s+Patent(?:\s+No\.?)?|EP|WO|CN)\s*[A-Z0-9,\-/]+)",
    re.IGNORECASE,
)


def _check_url_live(url: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """Perform a safe, bounded HTTP check on a website/repository URL."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {
            "url": url,
            "domain": parsed.netloc or None,
            "reachable": False,
            "http_status": None,
            "final_url": None,
            "page_title": None,
            "last_modified": None,
            "error": "invalid URL format",
        }

    headers = {"User-Agent": "ResearchIntegrityChecker/1.0 (+academic-link-check)"}
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            allow_redirects=True,
            headers=headers,
            stream=True,
        )
        # Read at most 64 KB to extract <title>
        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=8192):
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total >= 65536:
                break
        resp.close()
        body = b"".join(chunks).decode("utf-8", errors="replace")
        m = _TITLE_RE.search(body)
        page_title = html.unescape(re.sub(r"\s+", " ", m.group(1)).strip())[:200] if m else None
        reachable = 200 <= resp.status_code < 400
        return {
            "url": url,
            "domain": urlparse(resp.url).netloc or parsed.netloc,
            "reachable": reachable,
            "http_status": resp.status_code,
            "final_url": resp.url,
            "page_title": page_title,
            "last_modified": resp.headers.get("Last-Modified"),
            "error": None if reachable else f"HTTP {resp.status_code}",
        }
    except requests.RequestException as exc:
        return {
            "url": url,
            "domain": parsed.netloc,
            "reachable": False,
            "http_status": None,
            "final_url": None,
            "page_title": None,
            "last_modified": None,
            "error": type(exc).__name__,
        }


def verify_non_article_reference(
    raw_text: str,
    classification: ClassificationResult,
    *,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Run type-specific verification for non-article references and return structured metadata."""
    cat = classification.category
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    urls = classification.urls
    primary_url = urls[0] if urls else None
    doi = first_doi(raw_text)

    non_applicable = {
        "Article retraction verification": "NOT_APPLICABLE — non-journal reference type",
        "Journal indexing / UGC-CARE": "NOT_APPLICABLE — not a scholarly journal article",
    }

    if cat in (ReferenceCategory.WEBSITE, ReferenceCategory.ORGANIZATION_REPORT, ReferenceCategory.SOFTWARE):
        url_check = _check_url_live(primary_url) if (allow_network and primary_url) else None
        if primary_url is None:
            id_status = "URL_MISSING"
            explanation = (
                f"Classified as {cat.value}, but no URL was found to verify online availability. "
                "Article retraction verification does not apply."
            )
        elif not allow_network:
            id_status = "UNCHECKED_OFFLINE"
            explanation = (
                f"Classified as {cat.value} ({primary_url}). Offline mode skipped live HTTP check. "
                "Article retraction verification does not apply."
            )
        elif url_check and url_check["reachable"]:
            id_status = "WEBSITE_IDENTIFIED"
            explanation = (
                "This reference identifies an online resource rather than a scholarly journal article. "
                "URL reachability was verified independently; accessibility does not establish peer-reviewed trustworthiness."
            )
        else:
            id_status = "URL_UNREACHABLE"
            err = (url_check or {}).get("error") or "unreachable"
            explanation = (
                f"Classified as {cat.value}, but the target URL could not be reached ({err}). "
                "Unreachable websites are not retracted papers; please verify manually."
            )

        return {
            "reference_category": cat.value,
            "classification_confidence": classification.confidence,
            "classification_signals": classification.signals,
            "identity_status": id_status,
            "organization": classification.organization_or_author,
            "title": (url_check or {}).get("page_title") or classification.title_hint,
            "year": classification.extracted_year,
            "url": primary_url,
            "doi": doi,
            "url_check": url_check,
            "verification_method": "URL & HTTP availability check",
            "applicable_checks": [
                "URL format validation",
                "HTTP reachability & domain check",
                "Page title & organization extraction",
            ],
            "non_applicable_checks": non_applicable,
            "explanation": explanation,
            "checked_at": now_iso,
        }

    if cat == ReferenceCategory.DATASET:
        ids = extract_identifiers(raw_text)
        dataset_arxiv = ids.get("arxiv")
        dataset_doi = doi or (arxiv_to_doi(dataset_arxiv) if dataset_arxiv else None)
        url_check = _check_url_live(primary_url) if (allow_network and primary_url) else None
        id_status = "DATASET_IDENTIFIED" if (dataset_doi or (url_check and url_check["reachable"])) else "DATASET_METADATA_ONLY"
        return {
            "reference_category": cat.value,
            "classification_confidence": classification.confidence,
            "classification_signals": classification.signals,
            "identity_status": id_status,
            "organization": classification.organization_or_author,
            "title": classification.title_hint or (url_check or {}).get("page_title"),
            "year": classification.extracted_year,
            "url": primary_url,
            "doi": dataset_doi,
            "arxiv_id": dataset_arxiv,
            "url_check": url_check,
            "verification_method": "Dataset identifier & repository check",
            "applicable_checks": ["Dataset repository/DOI identification", "URL availability check" if primary_url else "Metadata extraction"],
            "non_applicable_checks": non_applicable,
            "explanation": "This reference cites a research dataset rather than a journal article. Article retraction checks do not apply.",
            "checked_at": now_iso,
        }

    if cat in (ReferenceCategory.BOOK, ReferenceCategory.BOOK_CHAPTER):
        isbn_m = _ISBN_RE.search(raw_text)
        isbn = isbn_m.group(1).strip() if isbn_m else None
        return {
            "reference_category": cat.value,
            "classification_confidence": classification.confidence,
            "classification_signals": classification.signals,
            "identity_status": "BOOK_METADATA_EXTRACTED",
            "organization": classification.organization_or_author,
            "title": classification.title_hint,
            "year": classification.extracted_year,
            "isbn": isbn,
            "url": primary_url,
            "doi": doi,
            "verification_method": "Book/ISBN metadata extraction",
            "applicable_checks": ["ISBN & publisher metadata extraction"],
            "non_applicable_checks": non_applicable,
            "explanation": "Books and edited book chapters are not retracted in the same manner as journal articles.",
            "checked_at": now_iso,
        }

    if cat == ReferenceCategory.STANDARD:
        std_m = _STD_ID_RE.search(raw_text)
        std_id = std_m.group(1).strip() if std_m else None
        return {
            "reference_category": cat.value,
            "classification_confidence": classification.confidence,
            "classification_signals": classification.signals,
            "identity_status": "STANDARD_IDENTIFIED" if std_id else "STANDARD_METADATA_EXTRACTED",
            "organization": classification.organization_or_author,
            "title": classification.title_hint,
            "year": classification.extracted_year,
            "standard_id": std_id,
            "url": primary_url,
            "doi": doi,
            "verification_method": "Technical standard identifier extraction",
            "applicable_checks": ["Standard identifier & issuing body check"],
            "non_applicable_checks": non_applicable,
            "explanation": "Technical standards are governed by issuing standards bodies rather than journal retraction registries.",
            "checked_at": now_iso,
        }

    if cat == ReferenceCategory.THESIS:
        url_check = _check_url_live(primary_url) if (allow_network and primary_url) else None
        return {
            "reference_category": cat.value,
            "classification_confidence": classification.confidence,
            "classification_signals": classification.signals,
            "identity_status": "THESIS_IDENTIFIED",
            "organization": classification.organization_or_author,
            "title": classification.title_hint,
            "year": classification.extracted_year,
            "url": primary_url,
            "doi": doi,
            "url_check": url_check,
            "verification_method": "Thesis & institutional metadata extraction",
            "applicable_checks": ["Thesis degree & institution metadata extraction"],
            "non_applicable_checks": non_applicable,
            "explanation": "Academic theses and dissertations are evaluated via institutional repositories rather than journal retraction feeds.",
            "checked_at": now_iso,
        }

    if cat == ReferenceCategory.PATENT:
        pat_m = _PATENT_ID_RE.search(raw_text)
        pat_id = pat_m.group(1).strip() if pat_m else None
        return {
            "reference_category": cat.value,
            "classification_confidence": classification.confidence,
            "classification_signals": classification.signals,
            "identity_status": "PATENT_IDENTIFIED" if pat_id else "PATENT_METADATA_EXTRACTED",
            "organization": classification.organization_or_author,
            "title": classification.title_hint,
            "year": classification.extracted_year,
            "patent_id": pat_id,
            "url": primary_url,
            "verification_method": "Patent identifier extraction",
            "applicable_checks": ["Patent identifier extraction"],
            "non_applicable_checks": non_applicable,
            "explanation": "Patent publications are not tracked by scholarly journal retraction registries.",
            "checked_at": now_iso,
        }

    return {
        "reference_category": cat.value,
        "classification_confidence": classification.confidence,
        "classification_signals": classification.signals,
        "identity_status": "OTHER_UNCLASSIFIED",
        "organization": classification.organization_or_author,
        "title": classification.title_hint,
        "year": classification.extracted_year,
        "url": primary_url,
        "doi": doi,
        "verification_method": "Reference classification only",
        "applicable_checks": ["Reference-type classification"],
        "non_applicable_checks": non_applicable,
        "explanation": "This reference could not be classified as a scholarly journal or conference article.",
        "checked_at": now_iso,
    }
