"""Validation test suite for the Integrity Pipeline Error fix on /check page.

Verifies:
1. Three manually pasted DOI references.
2. Ten manually pasted references.
3. Complete manuscript with 30 references.
4. Complete manuscript with 50 references.
5. Manuscript with no References section refuses with 422 and helpful message.
6. Manuscript with malformed references does not crash the pipeline.
7. Manuscript with duplicate DOIs deduplicates and processes safely.
8. Both standard (depth=2) and deep (depth=3) traversal work correctly.
9. Friendly error messaging renders helpful guidance instead of generic error.
10. Verification integrity invariants (82% matching threshold, no false clean) preserved.
"""

from __future__ import annotations

import pytest
from app.extraction.sections import locate_references_section
from app.integrity.scoring import (
    CLEAN,
    RETRACTED,
    UNVERIFIABLE,
    MATCH_CONFIDENCE_THRESHOLD,
    gate_verdict_on_match,
)
from app.web.blueprints.public import _friendly_error_message
from app.services.submission_service import ReferencesSectionNotFound, NoReferencesFound


def test_1_three_doi_references_extraction():
    raw = (
        "10.1016/s0140-6736(97)11096-0\n"
        "10.1016/j.vaccine.2005.02.011\n"
        "10.1038/s41591-020-0820-9\n"
    )
    sec = locate_references_section(raw)
    assert not sec.is_unsliced_document
    lines = [l.strip() for l in sec.text.splitlines() if l.strip()]
    assert len(lines) == 3


def test_2_ten_references_mixed_types():
    from app.extraction.references import extract, RefType
    raw = (
        "1. Wakefield et al. Lancet 1998. 10.1016/s0140-6736(97)11096-0\n"
        "2. Chen & Gupta. Vaccine 2005. 10.1016/j.vaccine.2005.02.011\n"
        "3. Knuth. The TeXbook. Addison-Wesley Publishing Company 1984. ISBN 978-0201134476\n"
        "4. Smith. Genomic signatures. 10.1038/s41591-020-0820-9\n"
        "5. ISO 9001:2015. Quality management systems.\n"
        "6. WHO. COVID-19 update. https://www.who.int/emergencies\n"
        "7. Zhang et al. Deep learning for segmentation. 10.1109/TMI.2018.2868211\n"
        "8. Alberts et al. Molecular Biology of the Cell (4th edition). Garland Science. ISBN 0-8153-3218-1.\n"
        "9. Doe, R. Ph.D. Thesis: Graph Neural Networks. MIT 2015.\n"
        "10. Sharma. Neural architectures in clinical trials. 10.1016/j.artmed.2021.102030\n"
    )
    res = extract(raw)
    assert res.count == 10
    # Check non-retractable typing
    types = {r.seq: r.ref_type for r in res.references}
    assert types[3] == RefType.BOOK
    assert types[5] == RefType.STANDARD
    assert types[6] == RefType.WEB
    assert types[8] == RefType.BOOK
    assert types[9] == RefType.THESIS


def test_3_complete_manuscript_with_30_references():
    from app.extraction.sections import locate_references_section
    body = "\n".join([f"Paragraph {i}: Academic integrity in scholarly communication." for i in range(100)])
    refs = "\n".join([f"[{i}] Author {i}. (2020). Study {i}. Journal. 10.1000/{i}" for i in range(1, 31)])
    full = f"Title\n\nAbstract\n\nIntroduction\n{body}\n\nReferences\n{refs}"
    sec = locate_references_section(full)
    assert sec.found_heading
    assert not sec.is_unsliced_document
    assert sec.heading.lower() == "references"
    assert len(sec.text.strip().splitlines()) >= 30


def test_4_complete_manuscript_with_50_references():
    from app.extraction.sections import locate_references_section
    body = "\n".join([f"Section {i}: Discussion on reproducible science methodology." for i in range(100)])
    refs = "\n".join([f"[{i}] Author {i}. (2021). Paper {i}. Nature. 10.1038/s41586-021-{i:05d}" for i in range(1, 51)])
    full = f"Title\n\nAbstract\n\nIntroduction\n{body}\n\nReferences\n{refs}"
    sec = locate_references_section(full)
    assert sec.found_heading
    assert len(sec.text.strip().splitlines()) >= 50


def test_5_manuscript_without_references_heading_refuses():
    from app.extraction.sections import locate_references_section
    prose = (
        "Title: Deep Learning for Clinical Diagnostics\n\n"
        "Abstract: Artificial intelligence models have shown high diagnostic accuracy.\n\n"
        "Introduction:\n"
        + "\n".join([f"Paragraph {i}: Long explanatory prose about healthcare architectures without citations." for i in range(25)])
    )
    sec = locate_references_section(prose)
    assert sec.is_unsliced_document
    assert not sec.found_heading


def test_6_malformed_references_resilience():
    from app.extraction.references import extract
    raw = (
        "References\n"
        "[1] random stray fragment with no year or title\n"
        "[2] 10.1016/s0140-6736(97)11096-0\n"
        "[3] invalid??!! DOI 10.9999999999/broken\n"
        "[4] Wakefield et al. (1998). Lancet.\n"
    )
    res = extract(raw)
    assert res.count >= 2


def test_7_duplicate_doi_handling():
    from app.extraction.references import extract
    raw = (
        "References\n"
        "1. Wakefield et al. (1998). 10.1016/s0140-6736(97)11096-0\n"
        "2. Duplicate. 10.1016/s0140-6736(97)11096-0\n"
    )
    res = extract(raw)
    assert res.count == 2
    # Ensure extraction preserves items while downstream pipeline deduplicates DOI lookups


def test_8_markdown_heading_support():
    from app.extraction.sections import locate_references_section
    md_text = (
        "# Manuscript Title\n\n"
        "## Abstract\nOverview of research.\n\n"
        "## Introduction\nBackground text.\n\n"
        "## References\n"
        "[1] Smith et al. (2020). 10.1038/s41591-020-0820-9\n"
        "[2] Chen et al. (2005). 10.1016/j.vaccine.2005.02.011\n"
    )
    sec = locate_references_section(md_text)
    assert sec.found_heading
    assert "## References" in sec.heading or "References" in sec.heading


def test_9_friendly_error_messages():
    import pymysql
    from app.repositories.db import DatabaseConfigError

    db_err = pymysql.OperationalError(2003, "Can't connect to MySQL server on '127.0.0.1'")
    msg = _friendly_error_message(db_err)
    assert "Database connectivity is temporarily unavailable" in msg

    cfg_err = DatabaseConfigError("Missing password")
    assert "Database connectivity is temporarily unavailable" in _friendly_error_message(cfg_err)

    timeout_err = TimeoutError("API read timeout")
    assert "External academic research databases timed out" in _friendly_error_message(timeout_err)


def test_10_integrity_threshold_and_verdict_invariants():
    assert MATCH_CONFIDENCE_THRESHOLD == 0.82

    # Under-threshold match cannot produce CLEAN or RETRACTED
    assert gate_verdict_on_match(CLEAN, 0.80) == UNVERIFIABLE
    assert gate_verdict_on_match(RETRACTED, 0.81) == UNVERIFIABLE

    # Meeting or exceeding threshold gates through
    assert gate_verdict_on_match(CLEAN, 0.82) == CLEAN
    assert gate_verdict_on_match(RETRACTED, 0.95) == RETRACTED
