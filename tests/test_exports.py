"""Tests for the CSV, annotated-list and PDF exports (docs/08 §6.7).

THE THING THESE TESTS ARE REALLY PROTECTING. An export leaves the application
and stops being accompanied by the page's own caveats — the freshness banner,
the per-source rows, the sentence saying UNVERIFIABLE is not an accusation. A
supervisor reading a PDF attachment sees only what the PDF says. So most of
what follows asserts that each format still carries the data's limits with it,
because an export that quietly drops them overstates what the system knows,
which is the one failure docs/06 §1 rules out.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta

import pytest

from app.integrity.scoring import (
    CHAIN_RISK,
    CLEAN,
    CONCERN,
    NOT_APPLICABLE,
    RETRACTED,
    UNVERIFIABLE,
    VENUE_FLAG,
)
from app.services import export_service as ex
from app.services.report_service import (
    DepthBar,
    ReportItemView,
    ReportView,
    SourceRow,
)
from app.web.verdicts import presentation


def _item(seq, verdict, **kwargs) -> ReportItemView:
    look = presentation(verdict)
    defaults = dict(
        seq=seq, verdict=verdict, headline=look.headline, label=look.label,
        icon=look.icon, css_key=verdict.lower(),
        raw_reference=f"Author A. Reference {seq}. Journal. 2019.",
    )
    defaults.update(kwargs)
    return ReportItemView(**defaults)


def _report(items=None, **kwargs) -> ReportView:
    items = items if items is not None else [_item(1, RETRACTED)]
    counts = {v: 0 for v in (RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK,
                             CLEAN, UNVERIFIABLE, NOT_APPLICABLE)}
    for item in items:
        counts[item.verdict] = counts.get(item.verdict, 0) + 1
    defaults = dict(
        report_id=1, public_id="R0TESTTESTTESTTESTTESTTEST",
        score=45, band="MODERATE", band_css="moderate",
        created_at=datetime(2026, 10, 1, 9, 30),
        max_depth_used=2, nodes_visited=1234, method_version="v1",
        is_partial=False, needs_recompute=False,
        reference_count=len(items), counts=counts, items=items,
        data_asof=datetime(2026, 10, 1), data_age_days=0,
    )
    defaults.update(kwargs)
    return ReportView(**defaults)


# ---------------------------------------------------------------------------
# Provenance — the block every format has to carry
# ---------------------------------------------------------------------------

class TestProvenance:
    def test_names_the_mirror_date_and_age(self):
        lines = " ".join(ex._provenance_lines(_report()))
        assert "2026-10-01" in lines
        assert "mirror" in lines.lower()

    def test_a_stale_mirror_says_so_in_capitals(self):
        """A clean result against a three-week-old mirror is a weaker claim
        than one against today's, and the export is where that context is
        most easily lost."""
        report = _report(data_asof=datetime(2026, 9, 1), data_age_days=30)
        lines = " ".join(ex._provenance_lines(report))
        assert "STALE" in lines

    def test_a_partial_report_says_so(self):
        lines = " ".join(ex._provenance_lines(_report(is_partial=True)))
        assert "PARTIAL" in lines

    def test_a_stale_report_says_to_rerun(self):
        lines = " ".join(ex._provenance_lines(_report(needs_recompute=True)))
        assert "Re-run" in lines or "re-run" in lines

    def test_always_carries_the_method_version(self):
        """Without it a result cannot be reproduced, and two reports built by
        different method versions are not comparable."""
        assert any("v1" in line for line in ex._provenance_lines(_report()))

    def test_unknown_mirror_date_is_not_silently_omitted(self):
        report = _report(data_asof=None, data_age_days=None)
        lines = " ".join(ex._provenance_lines(report))
        assert "unknown" in lines.lower()


# ---------------------------------------------------------------------------
# Ordering
# ---------------------------------------------------------------------------

class TestReferenceOrder:
    """report_service orders items by SEVERITY, which is right for the page
    and wrong for every export."""

    def test_exports_restore_the_users_reference_order(self):
        items = [_item(3, RETRACTED), _item(1, CLEAN), _item(2, UNVERIFIABLE)]
        assert [i.seq for i in ex._in_reference_order(items)] == [1, 2, 3]

    def test_csv_rows_are_in_reference_order(self):
        report = _report([_item(8, RETRACTED), _item(2, CLEAN),
                          _item(5, UNVERIFIABLE)])
        body = ex.to_csv(report)
        rows = [r for r in csv.reader(io.StringIO(body))
                if r and not r[0].startswith("#")]
        assert [r[0] for r in rows[1:]] == ["2", "5", "8"]

    def test_annotated_list_is_in_reference_order(self):
        """The whole point of this export is pasting it back into a
        manuscript. A list running 1, 2, 3, 8, 6, 7 cannot be lined up
        against the original at all."""
        report = _report([_item(3, RETRACTED), _item(1, CLEAN),
                          _item(2, NOT_APPLICABLE)])
        text = ex.to_annotated_text(report)
        positions = [text.index(f"\n{n}. ") for n in (1, 2, 3)]
        assert positions == sorted(positions)


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

class TestCsv:
    def test_one_row_per_reference_plus_a_header(self):
        report = _report([_item(1, RETRACTED), _item(2, CLEAN),
                          _item(3, UNVERIFIABLE)])
        rows = [r for r in csv.reader(io.StringIO(ex.to_csv(report)))
                if r and not r[0].startswith("#")]
        assert len(rows) == 4
        assert rows[0] == ex.CSV_COLUMNS

    def test_a_reference_containing_commas_and_quotes_survives_intact(self):
        """The reason this is written with csv.writer. A hand-joined CSV
        shifts every later column on exactly the references a user most wants
        to inspect, and does it silently."""
        nasty = 'Smith, J. "Novel, striking" results; see also \'X\'. 2019.'
        report = _report([_item(1, RETRACTED, raw_reference=nasty)])
        rows = [r for r in csv.reader(io.StringIO(ex.to_csv(report)))
                if r and not r[0].startswith("#")]
        assert rows[1][ex.CSV_COLUMNS.index("raw_reference")] == nasty

    def test_a_newline_inside_a_reference_does_not_break_the_row_count(self):
        report = _report([_item(1, RETRACTED,
                                raw_reference="Line one\nline two. 2019."),
                          _item(2, CLEAN)])
        rows = [r for r in csv.reader(io.StringIO(ex.to_csv(report)))
                if r and not r[0].startswith("#")]
        assert len(rows) == 3

    def test_provenance_is_commented_so_the_header_row_still_parses(self):
        body = ex.to_csv(_report())
        assert body.startswith("# ")
        reader = csv.reader(io.StringIO(body))
        first_data_row = next(r for r in reader
                              if r and not r[0].startswith("#"))
        assert first_data_row == ex.CSV_COLUMNS

    def test_not_applicable_confidence_is_explained_not_left_blank(self):
        """An empty cell reads as zero confidence, which is a different claim
        from "we never attempted a match because the type is not
        retractable"."""
        report = _report([_item(1, NOT_APPLICABLE, reference_type="book")])
        rows = [r for r in csv.reader(io.StringIO(ex.to_csv(report)))
                if r and not r[0].startswith("#")]
        cell = rows[1][ex.CSV_COLUMNS.index("match_confidence_pct")]
        assert cell != ""
        assert "n/a" in cell

    def test_an_unmatched_reference_says_no_match(self):
        report = _report([_item(1, UNVERIFIABLE)])
        rows = [r for r in csv.reader(io.StringIO(ex.to_csv(report)))
                if r and not r[0].startswith("#")]
        assert rows[1][ex.CSV_COLUMNS.index("match_confidence_pct")] == "no match"

    def test_per_source_answers_are_preserved(self):
        item = _item(1, RETRACTED, sources=[
            SourceRow("Crossref", "retracted", "positive"),
            SourceRow("OpenAlex", "no notice recorded", "negative"),
        ])
        rows = [r for r in csv.reader(io.StringIO(ex.to_csv(_report([item]))))
                if r and not r[0].startswith("#")]
        cell = rows[1][ex.CSV_COLUMNS.index("sources_consulted")]
        assert "Crossref=retracted" in cell
        assert "OpenAlex=no notice recorded" in cell

    def test_disagreement_is_carried_through(self):
        item = _item(1, RETRACTED, disagreement=True)
        rows = [r for r in csv.reader(io.StringIO(ex.to_csv(_report([item]))))
                if r and not r[0].startswith("#")]
        assert rows[1][ex.CSV_COLUMNS.index("sources_disagree")] == "yes"

    def test_not_consulted_is_distinct_from_an_empty_source_list(self):
        rows = [r for r in csv.reader(io.StringIO(ex.to_csv(_report())))
                if r and not r[0].startswith("#")]
        assert rows[1][ex.CSV_COLUMNS.index("sources_consulted")] == "not consulted"

    def test_an_empty_report_still_produces_a_parseable_file(self):
        body = ex.to_csv(_report([], reference_count=0))
        rows = [r for r in csv.reader(io.StringIO(body))
                if r and not r[0].startswith("#")]
        assert rows == [ex.CSV_COLUMNS]


# ---------------------------------------------------------------------------
# Annotated reference list
# ---------------------------------------------------------------------------

class TestAnnotatedList:
    def test_reference_text_is_reproduced_verbatim(self):
        """Not reformatted into our own citation style. A rewritten reference
        would have to be checked against the original before it could be
        used, which defeats the purpose of the export."""
        original = "Wang Z, Wu Q. A paper. Microprocessors. 2020;77:103534."
        report = _report([_item(1, RETRACTED, raw_reference=original)])
        assert original in ex.to_annotated_text(report)

    def test_the_marker_sits_above_its_reference(self):
        report = _report([_item(1, RETRACTED)])
        lines = ex.to_annotated_text(report).splitlines()
        marker_line = next(i for i, l in enumerate(lines)
                           if "[RETRACTED]" in l)
        assert lines[marker_line + 1].startswith("1. ")

    @pytest.mark.parametrize("verdict,marker", [
        (RETRACTED, "[RETRACTED]"),
        (CONCERN, "[EXPRESSION OF CONCERN]"),
        (VENUE_FLAG, "[VENUE NOT LISTED]"),
        (CHAIN_RISK, "[CITES RETRACTED WORK]"),
        (UNVERIFIABLE, "[COULD NOT VERIFY]"),
    ])
    def test_each_flagged_verdict_gets_its_own_marker(self, verdict, marker):
        report = _report([_item(1, verdict)])
        assert marker in ex.to_annotated_text(report)

    def test_clean_and_not_applicable_are_kept_but_unmarked(self):
        """Dropping them would renumber the list against the manuscript."""
        report = _report([_item(1, CLEAN), _item(2, NOT_APPLICABLE),
                          _item(3, RETRACTED)])
        lines = ex.to_annotated_text(report).splitlines()
        for seq in (1, 2, 3):
            assert any(l.startswith(f"{seq}. ") for l in lines)

        def marker_above(seq: int) -> str:
            index = next(i for i, l in enumerate(lines)
                         if l.startswith(f"{seq}. "))
            return lines[index - 1]

        # Markers sit directly above their reference, so the line above an
        # unmarked one must be blank — not the previous reference's marker.
        assert marker_above(1) == ""
        assert marker_above(2) == ""
        assert ">>>" in marker_above(3)

    def test_the_unverifiable_disclaimer_appears_when_one_does(self):
        """docs/08 §6.4's non-negotiable. Without it the marker reads as an
        accusation the system cannot support."""
        report = _report([_item(1, UNVERIFIABLE)])
        text = ex.to_annotated_text(report)
        assert "does not mean" in text

    def test_the_disclaimer_is_omitted_when_nothing_is_unverifiable(self):
        report = _report([_item(1, RETRACTED)])
        assert "does not mean" not in ex.to_annotated_text(report)

    def test_confidence_is_shown_on_a_marker(self):
        item = _item(1, RETRACTED, match_confidence=0.83)
        assert "83%" in ex.to_annotated_text(_report([item]))

    def test_an_empty_report_does_not_raise(self):
        assert "ANNOTATED" in ex.to_annotated_text(_report([], reference_count=0))


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pdf_text():
    """Extract drawn text from a reportlab PDF, with no extra dependency.

    reportlab's default filter chain is /ASCII85Decode then /FlateDecode, so
    both are undone before the (...) string operands are read out.
    """
    pytest.importorskip("reportlab")
    import base64
    import re
    import zlib

    def extract(pdf: bytes) -> str:
        chunks = []
        for match in re.finditer(rb"stream\r?\n(.*?)endstream", pdf, re.S):
            data = match.group(1)
            try:
                data = base64.a85decode(data.strip(), adobe=True)
            except Exception:
                pass
            try:
                data = zlib.decompress(data)
            except Exception:
                pass
            chunks.append(data.decode("latin-1"))
        blob = " ".join(chunks)
        strings = re.findall(r"\((?:\\.|[^()\\])*\)", blob)
        return " ".join(s[1:-1] for s in strings)

    return extract


class TestPdf:
    def test_produces_a_valid_pdf(self, pdf_text):
        body = ex.to_pdf(_report())
        assert body[:5] == b"%PDF-"
        assert b"%%EOF" in body[-1024:]

    def test_carries_the_score_and_band(self, pdf_text):
        text = pdf_text(ex.to_pdf(_report(score=65, band="HIGH")))
        assert "65" in text
        assert "HIGH" in text

    def test_carries_the_provenance_block(self, pdf_text):
        """The whole point: a PDF read away from the application has to state
        its own limits."""
        text = pdf_text(ex.to_pdf(_report()))
        assert "Data provenance" in text
        assert "2026-10-01" in text
        assert "v1" in text

    def test_the_footer_names_the_method_on_every_page(self, pdf_text):
        """A printed report gets separated, and a loose sheet with verdicts on
        it has to say what produced it."""
        items = [_item(n, RETRACTED) for n in range(1, 26)]
        text = pdf_text(ex.to_pdf(_report(items)))
        assert text.count("Research Integrity Checker") >= 2
        assert "page 1" in text and "page 2" in text

    def test_shows_match_confidence_beside_every_verdict(self, pdf_text):
        """Without it a reader treats a 0.83 fuzzy match as being as certain
        as a DOI hit."""
        item = _item(1, RETRACTED, match_confidence=0.83,
                     match_method="fuzzy_title")
        text = pdf_text(ex.to_pdf(_report([item])))
        assert "83%" in text

    def test_includes_the_unverifiable_disclaimer(self, pdf_text):
        text = pdf_text(ex.to_pdf(_report([_item(1, UNVERIFIABLE)])))
        assert "does not mean" in text

    def test_lists_what_was_attempted_for_an_unverifiable_reference(
        self, pdf_text
    ):
        """docs/08 §6.4: without the list of what was tried, the reader cannot
        tell whether to trust the gap."""
        item = _item(1, UNVERIFIABLE,
                     attempted=["DOI extraction", "Crossref search"])
        text = pdf_text(ex.to_pdf(_report([item])))
        assert "Crossref search" in text

    def test_says_so_plainly_when_nothing_is_flagged(self, pdf_text):
        text = pdf_text(ex.to_pdf(_report([_item(1, CLEAN)])))
        assert "No reference was found" in text

    def test_reports_source_disagreement(self, pdf_text):
        item = _item(1, RETRACTED, disagreement=True, sources=[
            SourceRow("Crossref", "retracted", "positive"),
            SourceRow("OpenAlex", "no notice recorded", "negative"),
        ])
        text = pdf_text(ex.to_pdf(_report([item])))
        assert "disagree" in text

    @pytest.mark.parametrize("hostile", [
        "Smith & Jones. A paper. 2019.",
        "Results <0.05 and >0.01. 2019.",
        "A study of <i>in vitro</i> methods. 2019.",
        "Jones & Sons <Ltd>. A paper & more. 2019.",
    ])
    def test_markup_characters_in_a_reference_do_not_break_the_export(
        self, pdf_text, hostile
    ):
        """reportlab parses its own mini-markup, so an unescaped '&' or '<'
        raises deep inside it rather than rendering — one awkward citation
        would otherwise fail the whole export."""
        report = _report([_item(1, RETRACTED, raw_reference=hostile,
                               title=hostile)])
        assert ex.to_pdf(report)[:5] == b"%PDF-"

    def test_a_very_long_reference_paginates_rather_than_overprinting(
        self, pdf_text
    ):
        long_ref = "Author A. " + ("a very long title that keeps going " * 40)
        report = _report([_item(1, RETRACTED, raw_reference=long_ref)])
        body = ex.to_pdf(report)
        assert body[:5] == b"%PDF-"
        assert body.count(b"/Type /Page") - body.count(b"/Type /Pages") >= 2

    def test_an_empty_report_still_renders(self, pdf_text):
        assert ex.to_pdf(_report([], reference_count=0))[:5] == b"%PDF-"

    def test_a_report_with_no_created_at_still_renders(self, pdf_text):
        assert ex.to_pdf(_report(created_at=None))[:5] == b"%PDF-"

    def test_hex_helper_emits_the_form_reportlab_accepts(self):
        """hexval() returns '0xrrggbb', which <font color> rejects with
        "Invalid color value" — and only at build time, not on assignment."""
        from reportlab.lib import colors

        assert ex._hex(colors.HexColor("#B3261E")) == "#b3261e"

    def test_escape_handles_the_three_markup_characters(self):
        assert ex._escape("a & b < c > d") == "a &amp; b &lt; c &gt; d"
        assert ex._escape(None) == ""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

class TestExportRoutes:
    """The HTTP contract: a download, correctly typed, not cached."""

    @pytest.fixture
    def client(self, env):
        from app import create_app

        app = create_app()
        app.config.update(TESTING=True)
        return app.test_client()

    def test_a_missing_report_is_404_on_every_format(self, client, monkeypatch):
        from app.services import report_service

        # **kw absorbs viewer_user_id, which the routes now pass so that
        # ownership is applied in SQL rather than after the fetch.
        monkeypatch.setattr(report_service, "load_report",
                            lambda conn, pid, **kw: None)
        monkeypatch.setattr("app.repositories.db.connect",
                            lambda **kw: _FakeConn())
        for suffix in ("csv", "pdf", "txt"):
            assert client.get(f"/report/RNOPE/export.{suffix}").status_code == 404

    def test_chain_rejects_a_non_positive_sequence(self, client, monkeypatch):
        monkeypatch.setattr("app.repositories.db.connect",
                            lambda **kw: _FakeConn())
        assert client.get("/report/RNOPE/chain/0").status_code == 404


class _FakeConn:
    """Minimal stand-in so a route can reach its 404 without a database."""

    def cursor(self):
        raise AssertionError("no query should run on a 404 path")

    def close(self):
        pass
