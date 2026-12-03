"""Tests for Reference-Count Reconciliation & Extraction Invariants (3, 6, 10, 50 refs)."""

from __future__ import annotations

import pytest

from app.extraction.references import extract
from app.services.report_service import ReconciliationView


RETRACTED_TXT_FIXTURE = """[1] Wakefield AJ, Murch SH, Anthony A, et al. Ileal-lymphoid-nodular hyperplasia, non-specific colitis, and pervasive developmental disorder in children. The Lancet. 1998;351(9103):637-641. DOI: 10.1016/S0140-6736(97)11096-0
[2] Hwang WS, Ryu YJ, Park JH, et al. Evidence of a pluripotent human embryonic stem cell line derived from a cloned blastocyst. Science. 2004;303(5664):1669-1674. DOI: 10.1126/science.1094515
[3] Mehra MR, Desai SS, Ruschitzka F, Patel AN. Hydroxychloroquine or chloroquine with or without a macrolide for treatment of COVID-19: a multinational registry analysis. The Lancet. 2020. DOI: 10.1016/S0140-6736(20)31180-6"""


def _make_numbered_doc(n: int) -> str:
    return "\n".join(
        f"[{i}] A. Author{i}, \"Paper Title Number {i},\" Journal of Testing, vol. {i}, pp. 1-10, 202{i % 5}. doi:10.1234/test.{i:04d}"
        for i in range(1, n + 1)
    )


class TestExtractionCountsAndInvariants:
    def test_retracted_txt_3_references_reconciles_exactly(self):
        res = extract(RETRACTED_TXT_FIXTURE)
        assert res.total_detected == 3
        assert res.count == 3
        assert len(res.rejected_entries) == 0
        assert res.merged_doi_lines == 0
        assert res.total_detected == res.count + len(res.rejected_entries)

    @pytest.mark.parametrize("n", [3, 6, 10, 50])
    def test_exact_counts_for_3_6_10_50_references(self, n):
        res = extract(_make_numbered_doc(n))
        assert res.total_detected == n
        assert res.count == n
        assert len(res.rejected_entries) == 0
        assert res.total_detected == res.count + len(res.rejected_entries)

    def test_bare_doi_continuation_lines_are_merged_and_counted_never_separate_refs(self):
        # Unnumbered one-per-line with separate DOI lines -> 6 lines merge into 3 refs
        text_unnumbered = (
            "Wakefield AJ, Murch SH. Ileal-lymphoid-nodular hyperplasia. The Lancet. 1998.\n"
            "DOI: 10.1016/S0140-6736(97)11096-0\n"
            "Hwang WS, Ryu YJ. Evidence of a pluripotent stem cell line. Science. 2004.\n"
            "DOI: 10.1126/science.1094515\n"
            "Mehra MR, Desai SS. Hydroxychloroquine or chloroquine. The Lancet. 2020.\n"
            "DOI: 10.1016/S0140-6736(20)31180-6\n"
        )
        res = extract(text_unnumbered)
        assert res.count == 3
        assert res.merged_doi_lines == 3
        assert res.total_detected == res.count + len(res.rejected_entries)

        # Numbered with separate DOI lines -> 3 refs directly
        text_numbered = (
            "1. Wakefield AJ, Murch SH. Ileal-lymphoid-nodular hyperplasia. The Lancet. 1998.\n"
            "DOI: 10.1016/S0140-6736(97)11096-0\n"
            "2. Hwang WS, Ryu YJ. Evidence of a pluripotent stem cell line. Science. 2004.\n"
            "DOI: 10.1126/science.1094515\n"
            "3. Mehra MR, Desai SS. Hydroxychloroquine or chloroquine. The Lancet. 2020.\n"
            "DOI: 10.1016/S0140-6736(20)31180-6\n"
        )
        res2 = extract(text_numbered)
        assert res2.count == 3
        assert res2.total_detected == 3

    def test_short_rejected_entries_are_recorded_never_silently_dropped(self):
        text = (
            "[1] Too short\n"
            "[2] A. ValidAuthor, \"A Completely Valid Academic Paper Title,\" IEEE Trans., 2024.\n"
            "[3] B. AnotherAuthor, \"Second Valid Paper Title,\" Nature, 2023.\n"
        )
        res = extract(text)
        assert res.total_detected == 3
        assert res.count == 2
        assert len(res.rejected_entries) == 1
        assert res.rejected_entries[0]["text"] == "Too short"
        assert "too_short" in res.rejected_entries[0]["reason"]
        assert res.total_detected == res.count + len(res.rejected_entries)

    def test_reconciliation_view_invariants(self):
        rv = ReconciliationView(
            total_detected=7,
            successfully_parsed=6,
            rejected_count=1,
            duplicates_removed=1,
            persisted_unique=5,
            submitted_for_verification=5,
            verified_count=4,
            unresolved_count=1,
            retraction_findings_count=1,
            not_applicable_count=0,
        )
        assert rv.extraction_invariant_ok is True
        assert rv.persistence_invariant_ok is True


class TestMixedFormatExtractionAndDeduplication:
    """Tests for mixed-format extraction, multi-section headings, and deduplication."""

    EXACT_12_ENTRY_FIXTURE = (
        "GROUP A:\n"
        "Reference 1\n"
        "Wakefield AJ, Murch SH, Anthony A, et al. Ileal-lymphoid-nodular hyperplasia, "
        "non-specific colitis, and pervasive developmental disorder in children. "
        "The Lancet. 1998;351(9103):637-641. doi:10.1016/S0140-6736(97)11096-0\n\n"
        "Reference 2\n"
        "Hwang WS, Ryu YJ, Park JH, et al. Evidence of a pluripotent human embryonic "
        "stem cell line derived from a cloned blastocyst. Science. 2004;303(5664):1669-1674. "
        "doi:10.1126/science.1094515\n\n"
        "Reference 3\n"
        "Mehra MR, Desai SS, Ruschitzka F, Patel AN. Hydroxychloroquine or chloroquine "
        "with or without a macrolide for treatment of COVID-19: a multinational registry analysis. "
        "The Lancet. 2020;395(10240):1820. doi:10.1016/S0140-6736(20)31180-6\n\n"
        "Reference 4\n"
        "Jinek M, Chylinski K, Fonfara I, Hauer M, Doudna JA, Charpentier E. "
        "A programmable dual-RNA-guided DNA endonuclease in adaptive bacterial immunity. "
        "Science. 2012;337(6096):816-821. doi:10.1126/science.1225829\n\n"
        "Reference 5\n"
        "Cong L, Ran FA, Cox D, et al. Multiplex genome engineering using CRISPR/Cas systems. "
        "Science. 2013;339(6121):819-823. doi:10.1126/science.1231143\n\n"
        "Reference 6\n"
        "Mali P, Yang L, Esvelt KM, et al. RNA-guided human genome engineering via Cas9. "
        "Science. 2013;339(6121):823-826. doi:10.1126/science.1232033\n\n"
        "GROUP B:\n"
        "[1] Wakefield AJ, Murch SH, Anthony A, et al. Ileal-lymphoid-nodular hyperplasia, "
        "non-specific colitis, and pervasive developmental disorder in children. "
        "The Lancet. 1998;351(9103):637-641. doi:10.1016/S0140-6736(97)11096-0\n"
        "[2] Hwang WS, Ryu YJ, Park JH, et al. Evidence of a pluripotent human embryonic "
        "stem cell line derived from a cloned blastocyst. Science. 2004;303(5664):1669-1674. "
        "doi:10.1126/science.1094515\n"
        "[3] Mehra MR, Desai SS, Ruschitzka F, Patel AN. Hydroxychloroquine or chloroquine "
        "with or without a macrolide for treatment of COVID-19: a multinational registry analysis. "
        "The Lancet. 2020;395(10240):1820. doi:10.1016/S0140-6736(20)31180-6\n"
        "[4] Lee JS, Kallehauge TB, Pedersen LE, Kildegaard HF. Site-specific integration in "
        "CHO cells mediated by CRISPR/Cas9 and homology-directed DNA repair pathway. "
        "Scientific Reports. 2015;5:8572. doi:10.1038/srep08572\n"
        "[5] Li H, Durbin R. Fast and accurate short read alignment with Burrows-Wheeler transform. "
        "Bioinformatics. 2009;25(14):1754-1760. doi:10.1093/bioinformatics/btp324\n"
        "[6] Parker R, Sheth U. P bodies and the control of mRNA translation and degradation. "
        "Molecular Cell. 2007;25(5):635-646. doi:10.1016/j.molcel.2007.02.011\n"
    )

    def test_exact_12_entry_mixed_fixture_and_deduplication(self):
        from app.services.submission_service import deduplicate_references

        res = extract(self.EXACT_12_ENTRY_FIXTURE)
        assert res.split_strategy == "mixed_format"
        assert res.total_detected == 12
        assert res.count == 12
        assert res.rejected_entries == []

        unique, dups = deduplicate_references(res.references)
        assert len(unique) == 9
        assert len(dups) == 3
        assert {d["duplicate_of_seq"] for d in dups} == {1, 2, 3}

        rv = ReconciliationView(
            total_detected=res.total_detected,
            successfully_parsed=res.count,
            rejected_count=len(res.rejected_entries),
            duplicates_removed=len(dups),
            persisted_unique=len(unique),
            submitted_for_verification=len(unique),
            verified_count=len(unique),
            unresolved_count=0,
            retraction_findings_count=3,
            not_applicable_count=0,
        )
        assert rv.extraction_invariant_ok is True
        assert rv.persistence_invariant_ok is True

    def test_reference_heading_format_only(self):
        text = (
            "Reference 1\n"
            "Smith J. First paper on alpha. Nature. 2020. doi:10.1000/a1\n"
            "Reference 2: Doe A. Second paper on beta. Science. 2021. doi:10.1000/b2\n"
            "Ref. 3 - Lee K. Third paper on gamma. Cell. 2022. doi:10.1000/c3\n"
        )
        res = extract(text)
        assert res.split_strategy == "reference_headings"
        assert res.count == 3
        assert all("Reference" not in r.text and "Ref." not in r.text for r in res.references)

    def test_numbered_brackets_only(self):
        text = (
            "[1] Alpha A. Study one. J Med. 2020. doi:10.1000/1\n"
            "[2] Beta B. Study two. J Sci. 2021. doi:10.1000/2\n"
        )
        res = extract(text)
        assert res.split_strategy == "numbered_brackets"
        assert res.count == 2

    def test_all_numbering_formats_and_urls_and_missing_doi_and_separate_doi_lines(self):
        text = (
            "Reference 1\n"
            "Wakefield AJ. Ileal-lymphoid-nodular hyperplasia. Lancet. 1998.\n"
            "doi:10.1016/S0140-6736(97)11096-0\n\n"
            "[1] LearningRx. Cognitive training overview. [Online]. Available: https://www.learningrx.com (2012).\n"
            "1. Smith J. Paper without DOI in mixed list. Journal of Testing. 2021;10:1-9.\n"
            "2) Doe A. Paper with parenthesized number and URL. https://example.org/paper2. 2022.\n\n"
            "Brown K. Unnumbered bibliographic entry at the end. Science. 2023;12:44-50.\n"
        )
        res = extract(text)
        assert res.split_strategy == "mixed_format"
        assert res.count == 5
        assert res.total_detected == 5
        assert "10.1016/S0140-6736(97)11096-0" in res.references[0].text
        assert "https://www.learningrx.com" in res.references[1].text
        assert "Paper without DOI" in res.references[2].text
        assert "https://example.org/paper2" in res.references[3].text
        assert "Brown K." in res.references[4].text

    def test_multiple_reference_sections_preserved(self):
        text = (
            "Introduction\nSome short intro.\n\n"
            "References\n"
            "Reference 1\n"
            "Alpha A. Paper one in first section. Nature. 2020. doi:10.1000/sec1\n"
            "Reference 2\n"
            "Beta B. Paper two in first section. Science. 2021. doi:10.1000/sec2\n\n"
            "Additional References\n"
            "[1] Gamma G. Paper three in second section. Cell. 2022. doi:10.1000/sec3\n"
            "[2] Delta D. Paper four in second section. Lancet. 2023. doi:10.1000/sec4\n"
        )
        res = extract(text)
        assert res.count == 4
        assert "Alpha A." in res.references[0].text
        assert "Delta D." in res.references[3].text

    def test_deduplication_preserves_distinct_papers_with_similar_titles(self):
        from app.extraction.references import ExtractedReference, RefType
        from app.services.submission_service import deduplicate_references

        refs = [
            ExtractedReference(
                1,
                'Smith J. "A comprehensive survey of deep time series models." IEEE TPAMI. 2024.',
                RefType.ARTICLE,
            ),
            ExtractedReference(
                2,
                'Jones K. "A comprehensive survey of deep time series models." Neural Networks. 2025.',
                RefType.ARTICLE,
            ),
            ExtractedReference(
                3,
                'Smith J. "A comprehensive survey of deep time series models." IEEE TPAMI. 2024.',
                RefType.ARTICLE,
            ),
        ]
        unique, dups = deduplicate_references(refs)
        assert len(unique) == 2
        assert len(dups) == 1
        assert dups[0]["duplicate_of_seq"] == 1

    def test_large_54_reference_mixed_document(self):
        group_a = "\n".join(
            f"Reference {i}\nAuthor{i} A. Mixed format heading paper {i}. Journal A. 2020. doi:10.1000/mixa.{i}"
            for i in range(1, 28)
        )
        group_b = "\n".join(
            f"[{i}] Author{i} B. Mixed format bracket paper {i}. Journal B. 2021. doi:10.1000/mixb.{i}"
            for i in range(1, 28)
        )
        res = extract(f"GROUP A:\n{group_a}\n\nGROUP B:\n{group_b}")
        assert res.split_strategy == "mixed_format"
        assert res.total_detected == 54
        assert res.count == 54
        assert res.rejected_entries == []
