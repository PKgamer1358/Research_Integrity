"""Tests for locating the references section in a pasted manuscript.

docs/04 §4.2 Stage 1 lists this between "accept pasted text" and "split into
individual reference strings". It was missing, so extract() assumed the input
WAS a reference list — paste a whole paper and the body prose got split into
fragments that each resolved to nothing, producing a report full of
UNVERIFIABLE entries made out of the author's own sentences.

The tests that matter most are TestHeadingIsNotProse and
TestUnslicedDocument. The first guards against a heading matched in body text;
the second guards the case where guessing is worse than refusing.
"""

from __future__ import annotations

import pytest

from app.extraction.references import extract
from app.extraction.sections import (
    MAX_HEADING_LINE_CHARS,
    locate_references_section,
    looks_like_document,
)

PAPER = """Deep Learning for Medical Image Segmentation

Abstract
Medical image segmentation remains a central problem in the field.

Keywords: segmentation, deep learning

1. Introduction
Automated segmentation has been studied for decades [1]. Recent advances
have shifted the field, as the references cited by Smith make clear.

2. Methods
We trained on the dataset described in [2].

3. Conclusion
We presented a hybrid approach.

Acknowledgements
We thank the reviewers.

References
[1] Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation.
    Microprocessors. 2020. doi:10.1016/j.micpro.2020.103534
[2] Goodfellow I, Bengio Y. Deep Learning. MIT Press, 2016.

Appendix A
Supplementary derivations follow, omitted from the main text for brevity.
"""

BARE_LIST = """[1] Smith J. First paper here. Journal of Things. 2019.
[2] Doe A. Second paper here. Other Journal. 2020.
[3] Roe B. Third paper here. Third Journal. 2021."""


# ---------------------------------------------------------------------------
# Finding the heading
# ---------------------------------------------------------------------------

class TestLocateHeading:
    def test_a_paper_is_sliced_at_its_references_heading(self):
        result = locate_references_section(PAPER)
        assert result.found_heading
        assert result.heading == "References"
        assert "Wang Z" in result.text

    def test_the_body_is_discarded(self):
        result = locate_references_section(PAPER)
        assert "Introduction" not in result.text
        assert "We trained on the dataset" not in result.text
        assert result.body_chars_dropped > 300

    def test_a_trailing_appendix_is_discarded(self):
        """An appendix splits into fragments that look like references and are
        not — the references section is rarely the last thing in a document."""
        result = locate_references_section(PAPER)
        assert "Supplementary derivations" not in result.text
        assert result.tail_heading == "Appendix A"
        assert result.tail_chars_dropped > 0

    @pytest.mark.parametrize("heading", [
        "References", "REFERENCES", "references", "Reference",
        "Bibliography", "BIBLIOGRAPHY", "Works Cited", "Literature Cited",
        "Cited Literature", "Reference List", "List of References",
        "References:", "7. References", "VII. REFERENCES",
        "Section 7: References", "4) Bibliography",
    ])
    def test_heading_variants(self, heading):
        text = (f"Abstract\nSome prose about the work.\n\n{heading}\n"
                "[1] Smith J. A paper. Journal. 2019.\n"
                "[2] Doe A. Another. Journal. 2020.\n")
        result = locate_references_section(text)
        assert result.found_heading, heading
        assert "Smith J" in result.text

    @pytest.mark.parametrize("terminator", [
        "Appendix", "Appendix B", "Appendices", "Supplementary Material",
        "Supporting Information", "Author Contributions",
        "About the Authors", "Conflicts of Interest", "Competing Interests",
        "Funding", "Ethics Statement", "Data Availability Statement",
        "Figure Captions", "List of Tables", "Abbreviations", "Glossary",
    ])
    def test_terminator_variants(self, terminator):
        text = ("References\n"
                "[1] Smith J. A paper. Journal. 2019.\n"
                "[2] Doe A. Another. Journal. 2020.\n\n"
                f"{terminator}\n"
                "Some trailing content that is not a reference at all.\n")
        result = locate_references_section(text)
        assert result.tail_heading is not None, terminator
        assert "trailing content" not in result.text


class TestHeadingIsNotProse:
    """"references" occurs in body prose constantly."""

    def test_the_word_mid_sentence_is_not_a_heading(self):
        """PAPER contains "as the references cited by Smith make clear" in its
        introduction. Matching there would keep the whole body."""
        result = locate_references_section(PAPER)
        assert "as the references cited by Smith" not in result.text

    def test_a_long_line_starting_with_the_word_is_not_a_heading(self):
        text = ("References are important to scholarship and we discuss them "
                "at length below with examples.\n"
                "More prose follows here about the same topic.\n")
        result = locate_references_section(text)
        assert not result.found_heading

    def test_the_last_plausible_heading_wins(self):
        """A paper that discusses citation practice can carry the word as a
        heading earlier; a bibliography lives at the end."""
        text = ("Introduction\nReferences\nare important to scholarship and "
                "deserve careful study across disciplines.\n\n"
                "References\n"
                "[1] Wang Z. A real paper. J Things. 2019. doi:10.1234/abc\n"
                "[2] Doe A. Another real paper. J Things. 2020. doi:10.1234/d\n")
        result = locate_references_section(text)
        assert result.found_heading
        assert "are important to scholarship" not in result.text
        assert "Wang Z" in result.text

    def test_a_heading_followed_by_no_list_is_rejected(self):
        """The word can head a short discussion rather than a list. Requiring
        the slice to read as a bibliography is what stops that."""
        text = ("Abstract\nProse here about the study.\n\n"
                "References\nSee the online supplement.\n")
        result = locate_references_section(text)
        assert not result.found_heading

    def test_the_heading_line_length_is_bounded(self):
        assert MAX_HEADING_LINE_CHARS < 100


# ---------------------------------------------------------------------------
# Backwards compatibility — a bare list must be untouched
# ---------------------------------------------------------------------------

class TestBareReferenceList:
    def test_a_bare_list_is_returned_whole(self):
        result = locate_references_section(BARE_LIST)
        assert result.strategy == "whole_input"
        assert result.text == BARE_LIST
        assert result.body_chars_dropped == 0

    def test_a_bare_list_is_not_mistaken_for_a_document(self):
        assert looks_like_document(BARE_LIST) is False

    def test_extraction_of_a_bare_list_is_unchanged(self):
        result = extract(BARE_LIST)
        assert result.count == 3
        assert result.found_references_section is False
        assert result.is_unsliced_document is False

    def test_bibtex_is_not_searched_for_a_heading(self):
        """Structured formats carry their own delimiters; a document never
        arrives as BibTeX, so looking for a prose heading inside one is
        noise."""
        result = extract(
            "@article{a,\n author = {A},\n title = {A title here},\n"
            " journal = {J},\n year = {2020}\n}"
        )
        assert result.section_strategy == "whole_input"
        assert result.count == 1

    def test_empty_input(self):
        result = locate_references_section("")
        assert result.text == ""
        assert result.strategy == "whole_input"


# ---------------------------------------------------------------------------
# Document detection
# ---------------------------------------------------------------------------

class TestLooksLikeDocument:
    @pytest.mark.parametrize("heading", [
        "Abstract", "Introduction", "Background", "Related Work",
        "Literature Review", "Materials and Methods", "Methodology",
        "Results", "Discussion", "Conclusion", "Acknowledgements",
        "Keywords",
    ])
    def test_front_matter_marks_a_document(self, heading):
        assert looks_like_document(f"{heading}\nSome prose follows here.\n")

    def test_a_very_long_single_line_marks_a_document(self):
        """A manuscript paragraph pasted from a PDF is often one long line;
        references wrap but each entry is short."""
        assert looks_like_document("x " * 700)

    def test_several_long_lines_without_years_mark_a_document(self):
        prose = ("This is a long sentence of body text that carries no year "
                 "and no identifier whatsoever, continuing well past two "
                 "hundred characters so that it reads as a paragraph rather "
                 "than as any kind of bibliographic entry at all.\n") * 4
        assert looks_like_document(prose)

    def test_long_references_with_years_are_not_a_document(self):
        """The prose-density signal must not fire on a list of long
        references — they carry years and DOIs, which is the distinction."""
        refs = ("Smith J, Doe A, Roe B, Kumar R, Patel S, Wang Z, Wu Q. A "
                "rather long title that goes on at length about its subject "
                "matter in considerable detail. Journal of Very Long Titles "
                "and Extended Author Lists, volume 12, 2019. "
                "doi:10.1234/abc{}\n")
        text = "".join(refs.format(i) for i in range(5))
        assert looks_like_document(text) is False

    def test_empty(self):
        assert looks_like_document("") is False


# ---------------------------------------------------------------------------
# The case where guessing is worse than refusing
# ---------------------------------------------------------------------------

class TestUnslicedDocument:
    DOC_WITHOUT_HEADING = """Abstract
We study an important problem in the field.

1. Introduction
Prior work [1] established the baseline. Later work [2] improved on it and
the field has moved on considerably since, with many contributions.

2. Conclusion
We are done here.
"""

    def test_a_document_with_no_heading_is_flagged(self):
        result = locate_references_section(self.DOC_WITHOUT_HEADING)
        assert not result.found_heading
        assert result.looks_like_document
        assert result.is_unsliced_document

    def test_extraction_surfaces_the_flag(self):
        result = extract(self.DOC_WITHOUT_HEADING)
        assert result.is_unsliced_document

    def test_it_would_otherwise_produce_nonsense(self):
        """Why the flag exists. Splitting this yields entries made out of the
        author's own prose — each resolves to nothing, so the report comes
        back full of UNVERIFIABLE entries that look like a working result."""
        result = extract(self.DOC_WITHOUT_HEADING)
        assert result.count > 0, "it does produce entries, and they are junk"

    def test_the_pipeline_refuses_rather_than_reporting(self):
        """Checked BEFORE the empty case: a manuscript with no locatable
        bibliography yields a non-zero count of nonsense, so testing
        count == 0 first would let it straight through."""
        from app.services import submission_service

        with pytest.raises(submission_service.ReferencesSectionNotFound):
            submission_service.run_pipeline(
                None, self.DOC_WITHOUT_HEADING, depth=2, demo_mode=True)

    def test_a_bare_list_is_not_refused(self):
        """The refusal must not catch the ordinary case."""
        result = extract(BARE_LIST)
        assert not result.is_unsliced_document

    def test_a_sliced_document_is_not_refused(self):
        result = extract(PAPER)
        assert result.found_references_section
        assert not result.is_unsliced_document


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------

class TestExtractFromPaper:
    def test_only_the_bibliography_becomes_references(self):
        result = extract(PAPER)
        assert result.count == 2
        joined = " ".join(r.text for r in result.references)
        assert "Wang Z" in joined
        assert "Goodfellow" in joined
        assert "Introduction" not in joined
        assert "Supplementary" not in joined

    def test_types_are_still_detected(self):
        result = extract(PAPER)
        kinds = [r.ref_type for r in result.references]
        assert "article" in kinds
        assert "book" in kinds

    def test_the_heading_is_reported(self):
        result = extract(PAPER)
        assert result.section_heading == "References"
        assert result.body_chars_dropped > 0
        assert result.tail_heading == "Appendix A"

    def test_sequence_numbers_restart_from_one(self):
        """ref_seq is half of submission_reference's composite primary key, so
        numbering must not inherit the document's own offsets."""
        result = extract(PAPER)
        assert [r.seq for r in result.references] == [1, 2]

    def test_an_author_year_bibliography_works(self):
        """No numbered markers at all — requiring them would reject half of
        the humanities."""
        text = ("Introduction\nSome prose about the topic at hand.\n\n"
                "Bibliography\n"
                "Smith, J. (2019). A paper about things. Journal, 4(2), 112.\n"
                "Doe, A., & Roe, B. (2020). Another paper. Other Journal, 5.\n"
                "Kumar, R. (2015). A Handbook of Methods. Springer.\n")
        result = extract(text)
        assert result.count == 3
        assert result.section_heading == "Bibliography"

    def test_in_text_citation_markers_do_not_become_references(self):
        """[1] and [2] appear in the body; only the bibliography counts."""
        result = extract(PAPER)
        assert all("trained on the dataset" not in r.text
                   for r in result.references)
