"""Report exports: CSV, annotated reference list, and PDF (docs/08 §6.7).

Holds no SQL and makes no HTTP calls — it takes a ReportView that
report_service has already assembled and turns it into bytes.

WHAT EVERY EXPORT HAS TO CARRY, and why it is not optional. A report that
leaves the application stops being accompanied by the page's own caveats: the
freshness banner, the per-source rows, the "this does not mean it is bad"
sentence on the unverifiable card. A supervisor reading a PDF attachment sees
only what the PDF says. So each export repeats, in its own form:

  * the data-as-of date and its age, because a clean result against a
    three-week-old mirror is a weaker claim than one against today's
  * which sources answered, and which did not
  * the match confidence behind every verdict
  * that UNVERIFIABLE is not an accusation
  * the method version, so a result can be reproduced

Dropping any of those would make the export overstate what the system knows,
which is the one failure mode docs/06 §1 rules out.
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import datetime

from app.integrity.scoring import (
    CHAIN_RISK,
    CLEAN,
    CONCERN,
    NOT_APPLICABLE,
    RETRACTED,
    UNVERIFIABLE,
    VENUE_FLAG,
)
from app.services.report_service import ReportView

logger = logging.getLogger(__name__)

# Verdicts that mean "look at this". UNVERIFIABLE is included because it needs
# a manual check, and excluded from "flagged" wording because it is not a
# finding about the work.
ESCALATING = (RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK)

FRESHNESS_NOTE = {
    "fresh": "Mirror is current.",
    "aging": "Mirror is a few days old; a very recent notice may be missing.",
    "stale": "MIRROR IS STALE. A recent retraction may not appear here. "
             "Re-run this check against fresh data before relying on it.",
    "unknown": "Mirror age unknown — treat coverage as unverified.",
}

UNVERIFIABLE_DISCLAIMER = (
    "UNVERIFIABLE does not mean a reference is problematic. It means this "
    "system could not confidently match it to a known paper, so no claim is "
    "made about it either way. Check these by hand."
)

GENERAL_LIMITATIONS_DISCLAIMER = (
    "Important limitations: Verification outcomes reflect records available in the "
    "local Retraction Watch mirror and external scholarly registries (Crossref, "
    "OpenAlex, Europe PMC, PubMed, Semantic Scholar, OpenAIRE) at generation time. "
    "A CLEAN verdict indicates that no retraction notices or expressions of concern "
    "were found under configured matching rules (>= 82% match confidence); it does "
    "not guarantee that downstream citation networks were complete if upstream "
    "citation metadata was unavailable."
)


def _asof(report: ReportView) -> str:
    if report.data_asof is None:
        return "unknown"
    age = report.data_age_days
    suffix = f" ({age} day{'s' if age != 1 else ''} old)" if age is not None else ""
    return f"{report.data_asof:%Y-%m-%d}{suffix}"


def _sources_cell(item) -> str:
    """Per-source answers flattened for one CSV cell."""
    if not item.sources:
        return "not consulted"
    return "; ".join(f"{row.label}={row.state}" for row in item.sources)


def _confidence_cell(item) -> str:
    """Confidence as a percentage, or why there is none.

    An empty cell would read as zero confidence, which is a different claim
    from "we never attempted a match because the type is not retractable".
    """
    if item.match_confidence is not None:
        return f"{item.confidence_percent}"
    if item.verdict == NOT_APPLICABLE:
        return "n/a (not a retractable reference type)"
    return "no match"


def _authors_cell(item) -> str:
    authors = getattr(item, "authors", None) or []
    return "; ".join(str(a) for a in authors if a)


def _retraction_reasons_cell(item) -> str:
    reasons = [
        str(n.get("reasons")).strip()
        for n in (getattr(item, "notices", None) or [])
        if n.get("reasons")
    ]
    return "; ".join(reasons)


def _diagnostic_explanation(item) -> str:
    if hasattr(item, "diagnostic_explanation") and item.diagnostic_explanation:
        return item.diagnostic_explanation
    if getattr(item, "diagnostic_reason", None):
        return item.diagnostic_reason
    if getattr(item, "notes", None):
        return " | ".join(item.notes)
    return item.headline


# ---------------------------------------------------------------------------
# CSV — one row per reference (docs/08 §6.7)
# ---------------------------------------------------------------------------

CSV_COLUMNS = [
    "reference_number",
    "paper_title",
    "authors",
    "publication_year",
    "doi",
    "journal_or_conference",
    "verification_status",
    "verdict_meaning",
    "match_confidence_pct",
    "match_method",
    "reference_type",
    "retraction_reason",
    "retraction_notices",
    "publisher",
    "venue_listings",
    "sources_consulted",
    "sources_disagree",
    "chain_retracted_total",
    "chain_nodes_examined",
    "citation_data_available",
    "risk_score",
    "diagnostic_explanation",
    "notes",
    "raw_reference",
]


def _in_reference_order(items):
    """Items in the user's original reference order.

    report_service orders items by SEVERITY, which is right for the report
    page — the worst finding should be the first thing read. It is wrong for
    every export: the annotated list exists to be pasted back into a
    manuscript, and a list whose entries run 1, 2, 3, 8, 6, 7 cannot be lined
    up against the original at all. The CSV sorts for the same reason, since a
    reader scanning it alongside their bibliography expects the two to agree.

    The PDF keeps its severity GROUPING, because there the reader is reading
    rather than cross-referencing, but sorts within each group.
    """
    return sorted(items, key=lambda item: item.seq)


def to_csv(report: ReportView) -> str:
    """One row per reference, every verdict column (docs/08 §6.7).

    Written with csv.writer rather than by joining strings, because a
    reference string routinely contains commas, quotes and newlines — and a
    hand-joined CSV would silently shift every later column on exactly the
    references a user most wants to inspect.

    The provenance header is commented with a leading '#' so that spreadsheet
    software still reads the column row, while the export cannot be separated
    from the caveats that qualify it.
    """
    buffer = io.StringIO()

    for line in _provenance_lines(report):
        buffer.write(f"# {line}\n")
    buffer.write("#\n")

    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)

    for item in _in_reference_order(report.items):
        writer.writerow([
            item.seq,
            item.title or "",
            _authors_cell(item),
            item.pub_year or "",
            item.doi or "",
            item.venue_name or "",
            item.verdict,
            item.headline,
            _confidence_cell(item),
            item.match_method_label,
            item.reference_type,
            _retraction_reasons_cell(item),
            "; ".join(
                f"{n.get('nature', '?')}"
                + (f" {n['retraction_date']:%Y-%m-%d}"
                   if n.get("retraction_date") else "")
                for n in item.notices
            ),
            item.venue_publisher or "",
            "; ".join(
                f"{l.get('source', l.get('list_name', '?'))}={l.get('status', '?')}"
                for l in item.listings
            ),
            _sources_cell(item),
            "yes" if item.disagreement else "no",
            item.chain_retracted_total,
            item.chain_nodes_total,
            "yes" if item.refs_data_available else "no",
            f"{item.risk_score:g}",
            _diagnostic_explanation(item),
            " | ".join(item.notes),
            item.raw_reference,
        ])

    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Annotated reference list (docs/08 §6.7 — "the highest-value export")
# ---------------------------------------------------------------------------

ANNOTATION = {
    RETRACTED: "[RETRACTED]",
    CONCERN: "[EXPRESSION OF CONCERN]",
    VENUE_FLAG: "[VENUE NOT LISTED]",
    CHAIN_RISK: "[CITES RETRACTED WORK]",
    UNVERIFIABLE: "[COULD NOT VERIFY]",
    NOT_APPLICABLE: "",
}


def to_annotated_text(report: ReportView) -> str:
    """The user's own reference list with inline flags, ready to paste back.

    docs/08 §6.7 calls this the highest-value export, and the reason is that it
    is the only one shaped like the task: the user is revising a manuscript,
    not reading a report. So this preserves THEIR reference text verbatim and
    adds a marker above each one, rather than reformatting the citation into
    our own house style — a rewritten reference would have to be checked
    against the original before it could be used, which defeats the point.

    Clean and not-applicable references are left unmarked above their citation
    line so the list stays aligned with the manuscript, while carrying a concise
    verification explanation underneath.
    """
    lines: list[str] = []
    lines.append("ANNOTATED REFERENCE LIST")
    lines.append("=" * 72)
    for line in _provenance_lines(report):
        lines.append(line)
    lines.append("=" * 72)
    lines.append("")
    lines.append("Markers sit ABOVE flagged/unverified references. Your original")
    lines.append("reference text is reproduced unchanged underneath, followed by")
    lines.append("the verification verdict and explanation.")
    lines.append("")

    for item in _in_reference_order(report.items):
        marker = ANNOTATION.get(item.verdict, "")
        if marker:
            detail = [marker]
            if item.match_confidence is not None:
                detail.append(f"match confidence {item.confidence_percent}%")
            if item.verdict in (RETRACTED, CONCERN) and item.notices:
                dates = [f"{n['retraction_date']:%Y-%m-%d}"
                         for n in item.notices if n.get("retraction_date")]
                if dates:
                    detail.append(f"notice dated {dates[0]}")
                reasons = _retraction_reasons_cell(item)
                if reasons:
                    detail.append(f"reasons: {reasons}")
            if item.verdict == CHAIN_RISK:
                detail.append(
                    f"{item.chain_retracted_total} retracted in its citation chain"
                )
            lines.append(f">>> {'  |  '.join(detail)}")
        lines.append(f"{item.seq}. {item.raw_reference}")
        explanation = _diagnostic_explanation(item)
        if explanation:
            lines.append(f"    Verdict: {item.verdict} ({item.headline}) — {explanation}")
        lines.append("")

    if report.counts.get(UNVERIFIABLE):
        lines.append("-" * 72)
        lines.append(UNVERIFIABLE_DISCLAIMER)
    lines.append("-" * 72)
    lines.append(GENERAL_LIMITATIONS_DISCLAIMER)
    lines.append(f"Generated by Research Integrity Checker, method "
                 f"{report.method_version}.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Shared provenance block
# ---------------------------------------------------------------------------

def _provenance_lines(report: ReportView) -> list[str]:
    """The caveats every export has to carry out of the application with it."""
    lines = [
        f"Report {report.public_id}",
    ]
    if getattr(report, "document_title", None):
        lines.append(f"Document: {report.document_title}")
    if getattr(report, "submitted_at", None):
        lines.append(f"Submitted {report.submitted_at:%Y-%m-%d %H:%M}")
    lines.extend([
        f"Generated {report.created_at:%Y-%m-%d %H:%M}" if report.created_at
        else "Generated (time unrecorded)",
        f"Risk score {report.score}/100 ({report.band})",
        f"{report.reference_count} reference(s); "
        f"{report.problem_count} needing attention",
        f"Retraction Watch mirror as of {_asof(report)}",
        FRESHNESS_NOTE[report.data_freshness_state],
        f"Citation chain searched to depth {report.max_depth_used}; "
        f"{report.papers_examined:,} papers examined",
        f"Method version {report.method_version}",
    ])
    if report.is_partial:
        lines.append(
            "PARTIAL REPORT: at least one source could not be reached, so "
            "coverage is incomplete."
        )
    if report.needs_recompute:
        lines.append(
            "STALE: the underlying data changed after this report was built. "
            "Re-run the check."
        )
    if report.coverage_gap_count:
        if hasattr(report, "missing_citation_explanation") and report.missing_citation_explanation:
            lines.append(report.missing_citation_explanation)
        else:
            lines.append(
                f"{report.coverage_gap_count} reference(s) have no citation relationship data "
                "available — direct retraction status was checked, but their own reference lists could not be examined."
            )
    return lines


# ---------------------------------------------------------------------------
# PDF (docs/08 §6.7)
# ---------------------------------------------------------------------------

def to_pdf(report: ReportView) -> bytes:
    """A professionally formatted PDF report for academic review and sharing.

    reportlab, because it is a pure-Python wheel: weasyprint would be the
    better typesetter but needs GTK system libraries, which is a poor trade on
    a Windows machine that has to work reliably.

    Laid out with platypus flowables and a two-pass canvas for running headers
    and "page X of Y" footers so long reference lists paginate cleanly.
    """
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as pdfcanvas
    from reportlab.platypus import (
        HRFlowable,
        KeepTogether,
        PageBreak,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    # Verdict colours, chosen for contrast on WHITE PAPER and when printed in
    # greyscale. Verdicts always carry a text label alongside hue.
    verdict_colour = {
        RETRACTED: colors.HexColor("#B3261E"),
        CONCERN: colors.HexColor("#A1580B"),
        VENUE_FLAG: colors.HexColor("#8A6D00"),
        CHAIN_RISK: colors.HexColor("#5B3E8E"),
        CLEAN: colors.HexColor("#1E6B3A"),
        UNVERIFIABLE: colors.HexColor("#4A5568"),
        NOT_APPLICABLE: colors.HexColor("#6B7280"),
    }

    sheet = getSampleStyleSheet()
    body = ParagraphStyle(
        "ricBody", parent=sheet["BodyText"], fontSize=9, leading=12.5,
        alignment=TA_LEFT, spaceAfter=2, textColor=colors.HexColor("#1E293B"),
    )
    small = ParagraphStyle(
        "ricSmall", parent=body, fontSize=7.8, leading=10.5,
        textColor=colors.HexColor("#475569"),
    )
    mono = ParagraphStyle(
        "ricMono", parent=body, fontName="Courier",
        fontSize=7.5, leading=10, textColor=colors.HexColor("#334155"),
    )
    h1 = ParagraphStyle(
        "ricH1", parent=sheet["Heading1"], fontSize=16,
        leading=20, spaceAfter=2, textColor=colors.white, fontName="Helvetica-Bold",
    )
    h2 = ParagraphStyle(
        "ricH2", parent=sheet["Heading2"], fontSize=11.5,
        leading=14.5, spaceBefore=10, spaceAfter=4,
        textColor=colors.HexColor("#0F172A"), fontName="Helvetica-Bold",
    )
    kpi_num = ParagraphStyle(
        "ricKpiNum", parent=body, fontSize=14, leading=16,
        fontName="Helvetica-Bold", alignment=TA_LEFT,
    )
    right_small = ParagraphStyle("ricRightSmall", parent=small, alignment=TA_RIGHT)

    buffer = io.BytesIO()
    generated = report.created_at or datetime.now()
    submitted = getattr(report, "submitted_at", None) or generated

    class NumberedCanvas(pdfcanvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_page_states = []

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            num_pages = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                self._draw_chrome(num_pages)
                super().showPage()
            super().save()

        def _draw_chrome(self, page_count: int):
            self.saveState()
            page_num = self._pageNumber

            # Running header on pages 2+
            if page_num > 1:
                self.setStrokeColor(colors.HexColor("#CBD5E1"))
                self.setLineWidth(0.5)
                self.line(18 * mm, 285 * mm, 192 * mm, 285 * mm)
                self.setFont("Helvetica-Bold", 7.5)
                self.setFillColor(colors.HexColor("#334155"))
                self.drawString(
                    18 * mm, 287 * mm,
                    f"Research Integrity Checker  ·  Report {report.public_id}",
                )
                self.setFont("Helvetica", 7.5)
                self.setFillColor(colors.HexColor("#64748B"))
                self.drawRightString(
                    192 * mm, 287 * mm,
                    f"Risk Score: {report.score}/100 ({report.band})",
                )

            # Footer on every page
            self.setStrokeColor(colors.HexColor("#CBD5E1"))
            self.setLineWidth(0.5)
            self.line(18 * mm, 16 * mm, 192 * mm, 16 * mm)
            self.setFont("Helvetica", 7)
            self.setFillColor(colors.HexColor("#475569"))
            self.drawString(
                18 * mm, 11.5 * mm,
                f"Research Integrity Checker · report {report.public_id} · "
                f"method {report.method_version} · "
                f"mirror as of {_asof(report)}",
            )
            self.drawRightString(
                192 * mm, 11.5 * mm,
                f"page {page_num} of {page_count}",
            )
            self.restoreState()

    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=18 * mm, bottomMargin=22 * mm,
        title=f"RIC Integrity Report {report.public_id}",
        author="Research Integrity Checker",
        subject=f"Academic reference integrity verification, method {report.method_version}",
    )

    story: list = []

    # -- Brand Header Banner -----------------------------------------------
    brand_banner = Table(
        [[Paragraph("RESEARCH INTEGRITY CHECKER", h1)],
         [Paragraph(
             "<font color='#CBD5E1' size='8.5'>Scholarly Reference &amp; Citation Integrity Verification Report</font>",
             body,
         )]],
        colWidths=[None],
    )
    brand_banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#0F172A")),
        ("LINEBELOW", (0, -1), (-1, -1), 2.5, colors.HexColor("#2563EB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (0, 0), 10),
        ("BOTTOMPADDING", (0, 0), (0, 0), 1),
        ("TOPPADDING", (0, 1), (0, 1), 0),
        ("BOTTOMPADDING", (0, 1), (0, 1), 10),
    ]))
    story.append(brand_banner)
    story.append(Spacer(1, 8))

    # -- Report Metadata Grid ----------------------------------------------
    meta_rows = [
        [Paragraph("<b>Report ID</b>", small), Paragraph(f"<font face='Courier'>{_escape(report.public_id)}</font>", small),
         Paragraph("<b>Method Version</b>", small), Paragraph(_escape(report.method_version), small)],
        [Paragraph("<b>Submission Date</b>", small), Paragraph(f"{submitted:%d %B %Y, %H:%M} UTC", small),
         Paragraph("<b>Generated Date</b>", small), Paragraph(f"{generated:%d %B %Y, %H:%M} UTC", small)],
        [Paragraph("<b>References Checked</b>", small), Paragraph(f"{report.reference_count} submitted", small),
         Paragraph("<b>Papers Examined</b>", small), Paragraph(f"{report.papers_examined:,} distinct paper(s)", small)],
    ]
    if getattr(report, "document_title", None):
        meta_rows.insert(1, [
            Paragraph("<b>Document Title</b>", small),
            Paragraph(_escape(report.document_title), small),
            Paragraph("<b>Scan Depth</b>", small),
            Paragraph(f"{report.max_depth_used} level(s)", small),
        ])
    else:
        meta_rows.append([
            Paragraph("<b>Citation-Chain Depth</b>", small),
            Paragraph(f"{report.max_depth_used} level(s)", small),
            Paragraph("<b>Retraction Mirror</b>", small),
            Paragraph(_escape(_asof(report)), small),
        ])

    meta_table = Table(meta_rows, colWidths=[30 * mm, 57 * mm, 30 * mm, 57 * mm])
    meta_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E2E8F0")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(meta_table)
    story.append(Spacer(1, 8))

    # -- Risk Score & Retraction Summary -----------------------------------
    band_colour = {
        "CRITICAL": colors.HexColor("#991B1B"),
        "HIGH": colors.HexColor("#B3261E"),
        "MODERATE": colors.HexColor("#A1580B"),
        "MEDIUM": colors.HexColor("#A1580B"),
        "LOW": colors.HexColor("#1E6B3A"),
    }.get(report.band.upper(), colors.HexColor("#444444"))

    retracted_n = report.counts.get(RETRACTED, 0)
    concern_n = report.counts.get(CONCERN, 0)
    clean_n = report.counts.get(CLEAN, 0)
    unverifiable_n = report.counts.get(UNVERIFIABLE, 0)
    chain_n = report.counts.get(CHAIN_RISK, 0)

    if retracted_n or concern_n or chain_n:
        exec_summary = (
            f"<b>Retraction summary:</b> {retracted_n} directly retracted reference(s), "
            f"{concern_n} expression(s) of concern, and {chain_n} reference(s) citing retracted work "
            f"identified across {report.reference_count} submitted reference(s)."
        )
    elif unverifiable_n:
        exec_summary = (
            f"<b>Retraction summary:</b> No direct retraction notices found among matched references; "
            f"{unverifiable_n} of {report.reference_count} reference(s) could not be matched with >=82% confidence "
            "and require manual verification."
        )
    else:
        exec_summary = (
            f"<b>Retraction summary:</b> No retraction notices or expressions of concern were found "
            f"across {report.reference_count} reference(s) checked."
        )

    score_table = Table(
        [[Paragraph(f"<font size=22><b>{report.score}</b></font>"
                    f"<font size=10>/100</font>", body),
          Paragraph(f"<b><font color='{_hex(band_colour)}'>"
                    f"{_escape(report.band)} RISK</font></b> &nbsp;·&nbsp; "
                    f"{report.problem_count} of {report.reference_count} "
                    f"reference(s) needing attention<br/>"
                    f"<font size='8.2' color='#334155'>{exec_summary}</font>", body)]],
        colWidths=[32 * mm, None],
    )
    score_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFFFFF")),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#94A3B8")),
        ("LINEBEFORE", (0, 0), (0, -1), 3, band_colour),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(score_table)
    story.append(Spacer(1, 8))

    # -- Four Key Counts Strip (always shows RETRACTED, CONCERN, CLEAN, UNVERIFIABLE) --
    kpi_table = Table(
        [[
            Paragraph(f"<font color='#B3261E'>{retracted_n}</font><br/><font size='7.2' color='#475569'>RETRACTED</font>", kpi_num),
            Paragraph(f"<font color='#A1580B'>{concern_n}</font><br/><font size='7.2' color='#475569'>CONCERN</font>", kpi_num),
            Paragraph(f"<font color='#1E6B3A'>{clean_n}</font><br/><font size='7.2' color='#475569'>CLEAN</font>", kpi_num),
            Paragraph(f"<font color='#4A5568'>{unverifiable_n}</font><br/><font size='7.2' color='#475569'>UNVERIFIABLE</font>", kpi_num),
        ]],
        colWidths=[43.5 * mm, 43.5 * mm, 43.5 * mm, 43.5 * mm],
    )
    kpi_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E2E8F0")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(kpi_table)
    story.append(Spacer(1, 6))

    # -- Breakdown Table ---------------------------------------------------
    story.append(Paragraph("Breakdown", h2))
    rows = [["Verdict", "Count", "Meaning"]]
    from app.web.verdicts import presentation
    for verdict in (RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK,
                    UNVERIFIABLE, NOT_APPLICABLE, CLEAN):
        count = report.counts.get(verdict, 0)
        if not count:
            continue
        rows.append([
            Paragraph(f"<font color='{_hex(verdict_colour.get(verdict, colors.black))}'>"
                      f"<b>{verdict}</b></font>", body),
            str(count),
            Paragraph(presentation(verdict).headline, body),
        ])
    if len(rows) == 1:
        rows.append(["—", "0", Paragraph("No references present in this report.", body)])
    breakdown = Table(rows, colWidths=[38 * mm, 16 * mm, None], repeatRows=1)
    breakdown.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(breakdown)

    # -- Citation Metadata Coverage & Chain Analysis Summary ---------------
    story.append(Paragraph("Citation metadata coverage and chain analysis summary", h2))
    cov_rows = [
        [Paragraph("<b>Metric</b>", small), Paragraph("<b>Coverage</b>", small), Paragraph("<b>Notes</b>", small)],
        [Paragraph("Direct retraction verification", small),
         Paragraph(f"{report.references_checked_count} of {report.reference_count}", small),
         Paragraph("Submitted references evaluated directly against retraction registries.", small)],
        [Paragraph("Citation metadata availability", small),
         Paragraph(f"{report.references_with_citation_data_count} of {report.reference_count}", small),
         Paragraph("Matched papers with outgoing citation lists available in upstream indexes.", small)],
        [Paragraph("Citation chains examined", small),
         Paragraph(f"{report.references_chains_examined_count} of {report.reference_count}", small),
         Paragraph(f"Traversed to depth {report.max_depth_used}; {report.nodes_visited:,} chain node(s) and {report.papers_examined:,} distinct paper(s) examined.", small)],
    ]
    cov_table = Table(cov_rows, colWidths=[45 * mm, 32 * mm, None], repeatRows=1)
    cov_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(cov_table)

    # -- Provenance & Limitations ------------------------------------------
    story.append(Paragraph("Data provenance, important limitations and disclaimers", h2))
    for line in _provenance_lines(report):
        story.append(Paragraph(f"• {_escape(line)}", small))
    story.append(Paragraph(f"• {_escape(UNVERIFIABLE_DISCLAIMER)}", small))
    story.append(Paragraph(f"• {_escape(GENERAL_LIMITATIONS_DISCLAIMER)}", small))

    # -- Flagged references ------------------------------------------------
    flagged = _in_reference_order(
        [i for i in report.items if i.verdict in ESCALATING])
    unverifiable = _in_reference_order(
        [i for i in report.items if i.verdict == UNVERIFIABLE])
    clean_and_na = _in_reference_order(
        [i for i in report.items if i.verdict in (CLEAN, NOT_APPLICABLE)])

    story.append(PageBreak())
    story.append(Paragraph("References needing attention", h2))
    if not flagged:
        story.append(Paragraph(
            "No reference was found to be retracted, under an expression of "
            "concern, published in an unlisted venue, or citing retracted "
            "work.", body))
    for item in flagged:
        story.append(KeepTogether(_pdf_item_block(
            item, verdict_colour, body, small, mono,
            Paragraph, Spacer, HRFlowable, colors, mm,
        )))

    if unverifiable:
        story.append(Paragraph("Could not be verified", h2))
        story.append(Paragraph(UNVERIFIABLE_DISCLAIMER, small))
        story.append(Spacer(1, 4))
        for item in unverifiable:
            story.append(KeepTogether(_pdf_item_block(
                item, verdict_colour, body, small, mono,
                Paragraph, Spacer, HRFlowable, colors, mm,
            )))

    if clean_and_na:
        story.append(Paragraph("Verified clean and non-applicable references", h2))
        story.append(Paragraph(
            "The references below were either verified with no retraction evidence found "
            "across consulted sources or classified as non-retractable work types.",
            small,
        ))
        story.append(Spacer(1, 4))
        for item in clean_and_na:
            story.append(KeepTogether(_pdf_item_block(
                item, verdict_colour, body, small, mono,
                Paragraph, Spacer, HRFlowable, colors, mm,
            )))

    doc.build(story, canvasmaker=NumberedCanvas)
    return buffer.getvalue()


def _hex(colour) -> str:
    """A reportlab Color as the '#rrggbb' its markup parser accepts.

    hexval() returns '0xrrggbb', and the <font color> attribute rejects that
    with "Invalid color value" — a failure that surfaces only when a
    Paragraph is parsed, i.e. at build time rather than at assignment.
    """
    return "#" + colour.hexval()[2:]


def _escape(text: str) -> str:
    """Escape for reportlab's mini-markup.

    Necessary and easy to miss: a reference string containing '&' or '<' —
    '<i>in vitro</i>', 'Smith & Jones' — raises a parse error deep inside
    reportlab rather than rendering, so one awkward citation would fail the
    whole export.
    """
    return (str(text or "")
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;"))


def _pdf_item_block(item, verdict_colour, body, small, mono,
                    Paragraph, Spacer, HRFlowable, colors, mm) -> list:
    """One reference's block, kept together on a page where it fits."""
    hexcolour = _hex(verdict_colour.get(item.verdict, colors.black))
    block: list = [
        HRFlowable(width="100%", thickness=0.25,
                   color=colors.HexColor("#CBD5E1"), spaceAfter=4),
        Paragraph(
            f"<b><font color='{hexcolour}'>{item.verdict}</font></b>"
            f" &nbsp;·&nbsp; reference {item.seq}"
            f" &nbsp;·&nbsp; {_escape(item.headline)}", body),
    ]
    if item.title:
        block.append(Paragraph(f"<b>{_escape(item.title)}</b>", body))

    authors_list = getattr(item, "authors", None) or []
    if authors_list:
        display_authors = ", ".join(authors_list[:8])
        if len(authors_list) > 8:
            display_authors += f" (+{len(authors_list) - 8} more)"
        block.append(Paragraph(f"Authors: {_escape(display_authors)}", small))

    meta = [bit for bit in (
        _escape(item.venue_name) if item.venue_name else None,
        _escape(item.venue_publisher) if item.venue_publisher else None,
        str(item.pub_year) if item.pub_year else None,
        f"DOI: {_escape(item.doi)}" if item.doi else None,
    ) if bit]
    if meta:
        block.append(Paragraph(" · ".join(meta), small))

    # Confidence, always. A verdict without the confidence behind it invites
    # the reader to treat a 0.83 fuzzy match as being as certain as a DOI hit.
    block.append(Paragraph(
        f"Match: {_escape(item.match_method_label)}"
        + (f", confidence {item.confidence_percent}%"
           if item.confidence_percent is not None else ""), small))

    if item.notices:
        for notice in item.notices:
            date = (f"{notice['retraction_date']:%d %B %Y}"
                    if notice.get("retraction_date") else "date not recorded")
            reasons = notice.get("reasons")
            block.append(Paragraph(
                f"Notice: {_escape(notice.get('nature', 'unknown'))}, {date}"
                + (f" · {_escape(notice.get('notice_doi'))}"
                   if notice.get("notice_doi") else "")
                + (f"<br/>Retraction reason(s): {_escape(reasons)}"
                   if reasons else ""), small))

    if item.sources:
        block.append(Paragraph(
            "Sources: " + "; ".join(
                f"{_escape(s.label)} — {_escape(s.state)}" for s in item.sources
            ), small))
    if item.disagreement:
        block.append(Paragraph(
            "<b>Sources disagree about this reference.</b> The most severe "
            "answer is reported above.", small))

    if item.verdict == CHAIN_RISK or item.chain_nodes_total:
        bars = ", ".join(
            f"depth {b.depth}: {b.retracted} of {b.total}"
            for b in item.depth_bars if b.has_data
        )
        if bars:
            block.append(Paragraph(f"Citation chain — {bars}", small))
    elif item.verdict == CLEAN:
        cov_msg = (
            f"Citation metadata: available ({item.chain_nodes_total} reachable node(s))."
            if item.refs_data_available
            else "Citation metadata: unavailable for this paper (direct retraction status verified)."
        )
        block.append(Paragraph(cov_msg, small))

    if item.verdict == UNVERIFIABLE and item.attempted:
        block.append(Paragraph(
            "Attempted: " + "; ".join(_escape(a) for a in item.attempted),
            small))

    diag = getattr(item, "diagnostic_reason", None)
    if diag:
        block.append(Paragraph(f"Diagnostic explanation: {_escape(diag)}", small))

    for note in item.notes:
        block.append(Paragraph(f"Note: {_escape(note)}", small))

    block.append(Paragraph(f"Your reference: {_escape(item.raw_reference)}",
                           mono))
    block.append(Spacer(1, 6))
    return block
