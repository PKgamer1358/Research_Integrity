"""Tests for reference extraction (docs/04 §4.2 stage 1).

Pure — no database, no network.

The tests that matter most are TestDehyphenation and TestSplitStrategies,
because both failures they guard against are SILENT: a mangled word or a
shredded reference does not raise, it just fails to match later, and the user
sees "could not verify" with no indication why.
"""

from __future__ import annotations

import pytest

from app.extraction.references import (
    NON_RETRACTABLE,
    RefType,
    dehyphenate,
    detect_format,
    detect_type,
    extract,
)


class TestDehyphenation:
    def test_rejoins_a_word_broken_across_lines(self):
        """PDF text extraction produces "recogni-\\ntion". Joining naively
        yields "recogni- tion", which then fails every title match for no
        visible reason (docs/06 §3.3)."""
        assert dehyphenate("image recogni-\ntion using") == "image recognition using"

    def test_handles_whitespace_around_the_break(self):
        assert dehyphenate("recogni-  \n   tion") == "recognition"

    def test_does_not_join_a_hyphenated_surname(self):
        """"Smith-\\nJones" is a real surname, not a broken word. The next line
        starting uppercase is what distinguishes them."""
        assert dehyphenate("Smith-\nJones") == "Smith-\nJones"

    def test_does_not_join_when_the_next_line_starts_with_a_digit(self):
        """"COVID-\\n19" must survive."""
        assert dehyphenate("COVID-\n19 pandemic") == "COVID-\n19 pandemic"

    def test_leaves_an_ordinary_hyphen_alone(self):
        assert dehyphenate("state-of-the-art method") == "state-of-the-art method"

    def test_applies_during_extraction(self):
        result = extract("Author A. Image recogni-\ntion methods. Journal. 2019.")
        assert result.count == 1
        assert "recognition" in result.references[0].text


class TestFormatDetection:
    def test_bibtex(self):
        assert detect_format("@article{key2020,\n title = {X}\n}") == "bibtex"

    def test_ris(self):
        assert detect_format("TY  - JOUR\nTI  - A title\nER  - ") == "ris"

    def test_plain_text(self):
        assert detect_format("Smith J. A paper. Journal. 2019.") == "plain_text"


class TestSplitStrategies:
    """A reference routinely spans several lines, so splitting on newlines
    alone shreds it into fragments that each match nothing."""

    def test_numbered_brackets(self):
        result = extract(
            "[1] Smith J. First paper here. Journal of Things. 2019.\n"
            "[2] Doe A. Second paper here. Other Journal. 2020.\n"
            "[3] Roe B. Third paper here. Third Journal. 2021."
        )
        assert result.count == 3
        assert result.split_strategy == "numbered_brackets"
        assert result.references[0].text.startswith("Smith J.")

    def test_numbered_brackets_survive_a_multiline_reference(self):
        """THE case newline-splitting gets wrong."""
        result = extract(
            "[1] Smith J, Doe A, Roe B. A rather long title that wrapped\n"
            "    across two lines. Journal of Things, volume 4. 2019.\n"
            "[2] Other P. A second reference entirely. Journal. 2020."
        )
        assert result.count == 2
        assert "wrapped across two lines" in result.references[0].text

    def test_numbered_plain(self):
        result = extract(
            "1. Smith J. First paper here. Journal of Things. 2019.\n"
            "2. Doe A. Second paper here. Other Journal. 2020."
        )
        assert result.count == 2
        assert result.split_strategy == "numbered_plain"

    def test_blank_line_separated(self):
        result = extract(
            "Smith J. First paper here. Journal of Things. 2019.\n\n"
            "Doe A. Second paper here, which also wrapped\nonto a second line. 2020."
        )
        assert result.count == 2
        assert result.split_strategy == "blank_line_separated"

    def test_one_per_line_fallback(self):
        result = extract(
            "Smith J. First paper here. Journal of Things. 2019.\n"
            "Doe A. Second paper here. Other Journal. 2020."
        )
        assert result.count == 2
        assert result.split_strategy == "one_per_line"

    def test_a_year_mid_reference_is_not_mistaken_for_a_marker(self):
        """"2020. Smith" inside a reference must not start a new entry — the
        marker pattern requires the number to begin a LINE."""
        result = extract(
            "Smith J. A paper. Journal. 2019. 4. 112-118.\n"
            "Doe A. Another paper. Journal. 2020. 5. 220-229."
        )
        assert result.count == 2

    def test_blank_input(self):
        assert extract("").count == 0
        assert extract("   \n  \n ").count == 0

    def test_fragments_below_the_minimum_are_dropped(self):
        result = extract("Smith J. A proper reference here. Journal. 2019.\nx\n\n;")
        assert result.count == 1


class TestTypeDetection:
    def test_a_doi_wins_outright(self):
        """A reference carrying a DOI is almost always an article, and the
        heuristics produce false positives on real article references — a
        publisher field reading "Elsevier" would otherwise make a perfectly
        ordinary paper a book."""
        assert detect_type(
            "Smith J. A paper. Elsevier, 3rd edition. 2019. doi:10.1234/abc"
        ) == RefType.ARTICLE

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("Kumar R. A Handbook of Methods, 3rd edition. Springer, 2015.",
             RefType.BOOK),
            ("Patel S. Groundwater quality. PhD thesis, University of Delhi, 2016.",
             RefType.THESIS),
            ("Rao M. A dissertation on soil chemistry. 2014.", RefType.THESIS),
            ("ISO 9001:2015 Quality management systems.", RefType.STANDARD),
            ("IEEE Std 802.11-2020 Wireless LAN.", RefType.STANDARD),
            ("RFC 2616 Hypertext Transfer Protocol.", RefType.STANDARD),
            ("Open Data Portal. Air quality dataset. Zenodo, 2021.",
             RefType.DATASET),
            ("World Bank. Country profile. Available at https://example.org, "
             "accessed 2021.", RefType.WEB),
            ("Smith J. A chapter title. In: Doe A, editors. The Big Book. 2018.",
             RefType.CHAPTER),
            ("Smith J. An ordinary paper. Journal of Things. 2019.",
             RefType.ARTICLE),
        ],
    )
    def test_heuristics(self, text, expected):
        assert detect_type(text) == expected

    def test_chapter_is_checked_before_book(self):
        """A chapter reference usually also names a publisher, and would
        otherwise be classed as a book."""
        assert detect_type(
            "Smith J. A chapter. In: Doe A, ed. Collected Works. Springer, 2018."
        ) == RefType.CHAPTER

    def test_doi_org_url_does_not_make_it_a_web_reference(self):
        """The WEB pattern excludes doi.org specifically, or every modern
        article reference would be classed as a web page."""
        assert detect_type(
            "Smith J. A paper. Journal. 2019. https://doi.org/10.1234/abc"
        ) == RefType.ARTICLE

    def test_non_retractable_set_matches_the_spec(self):
        """docs/15 §A3 — these get NOT_APPLICABLE, which is deliberately
        distinct from UNVERIFIABLE."""
        assert NON_RETRACTABLE == {
            RefType.BOOK, RefType.CHAPTER, RefType.STANDARD,
            RefType.WEB, RefType.DATASET,
        }
        assert RefType.ARTICLE not in NON_RETRACTABLE
        assert RefType.THESIS not in NON_RETRACTABLE


class TestBibtex:
    def test_parses_entries_and_types(self):
        result = extract("""
            @article{wang2020,
              author = {Wang, Z and Wu, Q},
              title = {Automatic evaluation of Mandarin pronunciation},
              journal = {Microprocessors and Microsystems},
              year = {2020},
              doi = {10.1016/j.micpro.2020.103534}
            }
            @book{kumar2015,
              author = {Kumar, R},
              title = {A Handbook of Statistical Methods},
              publisher = {Springer},
              year = {2015}
            }
        """)
        assert result.source_format == "bibtex"
        assert result.count == 2
        assert result.references[0].ref_type == RefType.ARTICLE
        assert result.references[1].ref_type == RefType.BOOK

    def test_declared_type_beats_the_heuristics(self):
        """BibTeX @book is authoritative in a way "contains the word Springer"
        is not."""
        result = extract(
            "@book{k,\n author = {K},\n title = {Deep Learning Methods},\n"
            " publisher = {MIT Press},\n year = {2016}\n}"
        )
        assert result.references[0].ref_type == RefType.BOOK

    def test_doi_is_carried_into_the_flattened_text(self):
        result = extract(
            "@article{a,\n author = {A},\n title = {A title here},\n"
            " journal = {J},\n year = {2020},\n doi = {10.1234/abc}\n}"
        )
        assert "10.1234/abc" in result.references[0].text

    def test_inproceedings_is_an_article(self):
        result = extract(
            "@inproceedings{c,\n author = {C},\n"
            " title = {A conference paper title},\n"
            " booktitle = {Proceedings of Things},\n year = {2021}\n}"
        )
        assert result.references[0].ref_type == RefType.ARTICLE


class TestRis:
    def test_parses_records(self):
        result = extract(
            "TY  - JOUR\n"
            "AU  - Wang, Z\n"
            "TI  - Automatic evaluation of Mandarin pronunciation\n"
            "JO  - Microprocessors and Microsystems\n"
            "PY  - 2020\n"
            "DO  - 10.1016/j.micpro.2020.103534\n"
            "ER  - \n"
            "TY  - BOOK\n"
            "AU  - Kumar, R\n"
            "TI  - A Handbook of Statistical Methods\n"
            "PY  - 2015\n"
            "ER  - \n"
        )
        assert result.source_format == "ris"
        assert result.count == 2
        assert result.references[0].ref_type == RefType.ARTICLE
        assert result.references[1].ref_type == RefType.BOOK
        assert "10.1016/j.micpro.2020.103534" in result.references[0].text

    def test_a_record_without_a_terminator_is_still_flushed(self):
        result = extract(
            "TY  - JOUR\nAU  - Solo, S\nTI  - A lone record with no ER tag\n"
            "PY  - 2019\n"
        )
        assert result.count == 1


class TestLimits:
    def test_respects_the_reference_cap(self):
        """DECISIONS.md L2 caps a submission at 300 references."""
        paste = "\n".join(
            f"[{i}] Author {i}. A paper titled number {i} here. Journal. 2019."
            for i in range(1, 60)
        )
        result = extract(paste, max_references=10)
        assert result.count == 10
        assert result.truncated is True
        assert result.dropped_count == 49

    def test_not_truncated_when_under_the_cap(self):
        result = extract("Smith J. A paper here. Journal of Things. 2019.")
        assert result.truncated is False

    def test_sequence_numbers_are_contiguous_from_one(self):
        """ref_seq is half of submission_reference's composite primary key, so
        a gap or a duplicate is a constraint violation rather than cosmetic."""
        result = extract(
            "[1] Smith J. First paper here. Journal. 2019.\n"
            "[2] x\n"
            "[3] Roe B. Third paper here. Journal. 2021."
        )
        assert [r.seq for r in result.references] == list(
            range(1, result.count + 1)
        )


class TestIsRetractable:
    @pytest.mark.parametrize("ref_type", sorted(NON_RETRACTABLE))
    def test_non_retractable_types(self, ref_type):
        from app.extraction.references import ExtractedReference

        assert ExtractedReference(1, "x", ref_type).is_retractable is False

    @pytest.mark.parametrize("ref_type", [RefType.ARTICLE, RefType.THESIS])
    def test_retractable_types(self, ref_type):
        from app.extraction.references import ExtractedReference

        assert ExtractedReference(1, "x", ref_type).is_retractable is True


class TestMultilineLabelAndDoiMerging:
    def test_merges_bare_doi_line_and_drops_reference_label_headers(self):
        sample = (
            "**Reference 4**\n"
            "Jinek M, Chylinski K, Fonfara I, Hauer M, Doudna JA, Charpentier E. "
            "A programmable dual-RNA-guided DNA endonuclease in adaptive bacterial immunity. "
            "Science. 2012;337(6096):816–821.\n"
            "DOI: 10.1126/science.1225829\n"
            "**Reference 5**\n"
            "Cong L, Ran FA, Cox D, et al. Multiplex genome engineering using CRISPR/Cas systems. "
            "Science. 2013;339(6121):819–823.\n"
            "DOI: 10.1126/science.1231143\n"
            "**Reference 6**\n"
            "Mali P, Yang L, Esvelt KM, et al. RNA-Guided Human Genome Engineering via Cas9. "
            "Science. 2013;339(6121):823–826.\n"
            "DOI: 10.1126/science.1232033"
        )
        res = extract(sample)
        assert res.count == 3
        assert "10.1126/science.1225829" in res.references[0].text
        assert "10.1126/science.1231143" in res.references[1].text
        assert "10.1126/science.1232033" in res.references[2].text
        assert all("Reference 4" not in r.text for r in res.references)

    def test_bare_doi_list_does_not_merge_into_each_other(self):
        res = extract("DOI: 10.1126/science.1225829\nDOI: 10.1126/science.1231143")
        assert res.count == 2

    def test_strips_ieee_xplore_boilerplate_and_splits_merged_adjacent_ref(self):
        raw = (
            "[1] J. A. Fredricks, P. C. Blumenfeld, and A. H. Paris, "
            '"School engagement: Potential of the concept, state of the evidence," '
            "Rev. Educ. Res., vol. 74, no. 1, pp. 59–109, 2004. "
            "Authorized licensed use limited to: R V College of Engineering. "
            "Downloaded on October 13,2026 at 05:47:54 UTC from IEEE Xplore. Restrictions apply.\n"
            "[2] K. He, X. Zhang, S. Ren, and J. Sun, Deep Residual Learning, CVPR, 2016."
        )
        res = extract(raw)
        assert res.count == 2
        assert "Authorized licensed" not in res.references[0].text
        assert "2004" in res.references[0].text
        assert "2026" not in res.references[0].text
