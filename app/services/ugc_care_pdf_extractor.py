"""Extractor for the official UGC-CARE Final List PDF (10 Feb 2025 snapshot).

Source: https://www.ugc.gov.in/e-book/Final_list_of_UGC-CARE_journals.pdf
The official 100-page PDF is image-based with a light-grey diagonal watermark
("UGC-CARE List") behind a 6-column bordered table:
  Sr.No. | Journal Name | ISSN | E-ISSN | UGC-CARE Coverage Years | URL

This module:
1. Renders each page with PyMuPDF and removes the light-grey watermark.
2. Detects horizontal and vertical table grid lines to isolate exact cells.
3. Runs RapidOCR once per page and assigns OCR boxes to (row, col) cells.
4. Parses coverage start/end dates, normalises Print/Electronic ISSNs, and
   returns structured records with extraction metadata.
"""

from __future__ import annotations

import calendar
import json
import re
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any

import fitz

from app.clients.doaj import normalise_issn

_MONTHS: dict[str, int] = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

_DATE_TOKEN_RE = re.compile(
    r"(?:(\d{1,2})(?:st|nd|rd|th)?\s*)?([A-Za-z]+)\s*(\d{4})",
    re.IGNORECASE,
)


_MONTH_ALIASES: dict[str, int] = {
    **_MONTHS,
    "julv": 7,
    "februarv": 2,
    "febtuary": 2,
    "feburary": 2,
    "jume": 6,
    "januray": 1,
    "ocotber": 10,
    "octobor": 10,
    "novmber": 11,
    "decmber": 12,
}


def parse_coverage_period(raw: str | None) -> tuple[date | None, date | None]:
    """Parse 'From April 2020 to 10th February 2025' -> (2020-04-01, 2025-02-10).

    Resilient to OCR word reordering within a cell: extracts all date tokens
    and orders them chronologically.
    """
    if not raw:
        return None, None
    cleaned = re.sub(r"\s+", " ", raw.strip())
    parsed_dates: list[tuple[date, bool]] = []

    for m in _DATE_TOKEN_RE.finditer(cleaned):
        day_str, month_str, year_str = m.groups()
        month = _MONTH_ALIASES.get(month_str.lower())
        if not month:
            continue
        year = int(year_str)
        if not (1990 <= year <= 2030):
            continue
        if day_str:
            day = min(int(day_str), calendar.monthrange(year, month)[1])
            has_day = True
        else:
            day = 1
            has_day = False
        try:
            parsed_dates.append((date(year, month, day), has_day))
        except ValueError:
            continue

    # Handle OCR dropping 'February' in '10th 2025' (the official snapshot end date)
    if len(parsed_dates) == 1 and re.search(r"\b10th\b.*\b2025\b", cleaned, re.IGNORECASE):
        parsed_dates.append((date(2025, 2, 10), True))

    if not parsed_dates:
        return None, None
    if len(parsed_dates) == 1:
        return parsed_dates[0][0], None

    parsed_dates.sort(key=lambda t: t[0])
    start_d = parsed_dates[0][0]
    end_d, end_has_day = parsed_dates[-1]
    if not end_has_day:
        end_d = date(end_d.year, end_d.month, calendar.monthrange(end_d.year, end_d.month)[1])
    return start_d, end_d


def _clean_ocr_issn(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip().upper()
    if s in ("NA", "N/A", "NONE", "-", "--", ""):
        return None
    # Remove stray spaces or periods introduced by OCR
    s = re.sub(r"[\s.]+", "", s)
    # Fix common OCR digit confusions inside 8-char ISSN body
    if len(s) in (8, 9):
        s_clean = s.replace("-", "")
        if len(s_clean) == 8:
            body = (
                s_clean[:7]
                .replace("O", "0")
                .replace("I", "1")
                .replace("L", "1")
                .replace("S", "5")
            )
            chk = s_clean[7].replace("O", "0").replace("I", "1")
            s = f"{body[:4]}-{body[4:]}{chk}"
    return normalise_issn(s)


def _cluster_lines(indices: np.ndarray, min_gap: int = 8) -> list[int]:
    """Collapse adjacent pixel indices of a table border into single coordinates."""
    if len(indices) == 0:
        return []
    clusters: list[list[int]] = [[int(indices[0])]]
    for idx in indices[1:]:
        idx_i = int(idx)
        if idx_i - clusters[-1][-1] <= min_gap:
            clusters[-1].append(idx_i)
        else:
            clusters.append([idx_i])
    return [int(sum(c) / len(c)) for c in clusters]


@dataclass
class ExtractedUgcRecord:
    sr_no: int | None
    title: str
    print_issn: str | None
    electronic_issn: str | None
    coverage_raw: str
    coverage_start_date: str | None
    coverage_end_date: str | None
    journal_url: str | None
    page_number: int


def extract_ugc_care_pdf(
    pdf_path: str | Path,
    *,
    start_page: int = 0,
    end_page: int | None = None,
    max_pages: int | None = None,
    dpi: int = 120,
) -> tuple[list[ExtractedUgcRecord], dict[str, Any]]:
    """Extract all journal rows from the official UGC-CARE PDF."""
    import gc
    from rapidocr_onnxruntime import RapidOCR

    ocr = RapidOCR(use_angle_cls=False)
    doc = fitz.open(str(pdf_path))
    stop_page = len(doc) if end_page is None else min(len(doc), end_page)
    if max_pages is not None:
        stop_page = min(stop_page, start_page + max_pages)
    scale = dpi / 72.0
    mat = fitz.Matrix(scale, scale)

    records: list[ExtractedUgcRecord] = []
    pages_processed = 0

    for pno in range(start_page, stop_page):
        pix = doc[pno].get_pixmap(matrix=mat, colorspace=fitz.csGRAY)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)

        # Threshold out the light-grey watermark (~180-220) while keeping black text/lines (<150)
        clean = np.where(arr < 155, arr, 255).astype(np.uint8)
        dark = clean < 130

        # Detect horizontal & vertical table grid lines
        h_proj = dark.mean(axis=1)
        v_proj = dark.mean(axis=0)
        h_lines = _cluster_lines(np.where(h_proj > 0.55)[0], min_gap=10)
        v_lines = _cluster_lines(np.where(v_proj > 0.45)[0], min_gap=15)

        if len(h_lines) < 2 or len(v_lines) < 7:
            continue

        # Expect 7 vertical borders -> 6 columns
        if len(v_lines) > 7:
            # Keep the outermost + 5 strongest interior borders
            v_lines = sorted(v_lines, key=lambda x: v_proj[x], reverse=True)[:7]
            v_lines.sort()

        rgb = np.stack([clean, clean, clean], axis=-1)
        ocr_res, _ = ocr(rgb)
        if not ocr_res:
            continue

        # Build cell text matrix [row][col]
        n_rows = len(h_lines) - 1
        n_cols = 6
        grid: list[list[list[tuple[float, str]]]] = [
            [[] for _ in range(n_cols)] for _ in range(n_rows)
        ]

        for box, text, _conf in ocr_res:
            if not text or not text.strip():
                continue
            xs = [pt[0] for pt in box]
            ys = [pt[1] for pt in box]
            cx = sum(xs) / 4.0
            cy = sum(ys) / 4.0

            r_idx = None
            for r in range(n_rows):
                if h_lines[r] <= cy <= h_lines[r + 1]:
                    r_idx = r
                    break
            c_idx = None
            for c in range(n_cols):
                if v_lines[c] <= cx <= v_lines[c + 1]:
                    c_idx = c
                    break
            if r_idx is not None and c_idx is not None:
                grid[r_idx][c_idx].append((cy, text.strip()))

        for r in range(n_rows):
            cells = []
            for c in range(n_cols):
                items = sorted(grid[r][c], key=lambda t: t[0])
                # Join wrapped lines: no space for URLs, space for prose
                if c == 5:
                    cells.append("".join(t for _, t in items).strip())
                else:
                    cells.append(" ".join(t for _, t in items).strip())

            sr_raw, title_raw, issn_raw, eissn_raw, cov_raw, url_raw = cells
            # Skip header row
            if "journal name" in title_raw.lower() or "sr.no" in sr_raw.lower():
                continue
            if not title_raw:
                continue

            sr_digits = re.sub(r"\D", "", sr_raw)
            sr_no = int(sr_digits) if sr_digits else None
            p_issn = _clean_ocr_issn(issn_raw)
            e_issn = _clean_ocr_issn(eissn_raw)
            start_d, end_d = parse_coverage_period(cov_raw)

            url_clean = url_raw.strip()
            if url_clean.upper() in ("NA", "N/A", "NONE", "-", ""):
                url_clean = None

            records.append(
                ExtractedUgcRecord(
                    sr_no=sr_no,
                    title=re.sub(r"\s+", " ", title_raw).strip(),
                    print_issn=p_issn,
                    electronic_issn=e_issn,
                    coverage_raw=cov_raw,
                    coverage_start_date=start_d.isoformat() if start_d else None,
                    coverage_end_date=end_d.isoformat() if end_d else None,
                    journal_url=url_clean,
                    page_number=pno + 1,
                )
            )
        pages_processed += 1
        if pages_processed % 10 == 0:
            gc.collect()

    meta = {
        "source_pdf": str(pdf_path),
        "source_url": "https://www.ugc.gov.in/e-book/Final_list_of_UGC-CARE_journals.pdf",
        "source_pub_date": "2025-07-16",
        "snapshot_as_of": "2025-02-10",
        "pages_total": len(doc),
        "pages_processed": pages_processed,
        "records_extracted": len(records),
    }
    return records, meta


def save_extracted_snapshot(
    records: list[ExtractedUgcRecord],
    meta: dict[str, Any],
    json_path: str | Path,
) -> Path:
    out = Path(json_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "metadata": meta,
        "records": [asdict(r) for r in records],
    }
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return out
