"""Tests for reference matching (docs/06 §3).

The confidence formula and threshold are the project's single most consequential
judgement call, because every verdict is gated on them. docs/06 §3.2 fixes the
weights and DECISIONS.md M1 fixes the threshold at 0.820, so these tests assert
the numbers directly: if a weight is ever "tuned" to make a demo look better,
the arithmetic tests fail and say so.
"""

from __future__ import annotations

import pytest

from app.integrity.scoring import MATCH_CONFIDENCE_THRESHOLD
from app.matching import matcher as m
from app.matching.doi import extract_dois, first_doi


class TestWeights:
    def test_weights_match_the_spec_and_sum_to_one(self):
        assert (m.WEIGHT_TITLE, m.WEIGHT_AUTHORS, m.WEIGHT_YEAR) == (0.55, 0.25, 0.20)
        assert m.WEIGHT_TITLE + m.WEIGHT_AUTHORS + m.WEIGHT_YEAR == pytest.approx(1.0)

    def test_threshold_is_the_decided_value(self):
        assert MATCH_CONFIDENCE_THRESHOLD == 0.820

    def test_a_perfect_title_alone_cannot_clear_the_threshold(self):
        """0.55 < 0.820. This is the heart of the design: a title match on its
        own is never enough to assert a retraction against someone's work."""
        assert m.WEIGHT_TITLE < MATCH_CONFIDENCE_THRESHOLD

    def test_title_plus_year_alone_cannot_clear_it_either(self):
        """0.55 + 0.20 = 0.75. Author evidence is required for a fuzzy match,
        so a reference to an unlinked paper stays UNVERIFIABLE."""
        assert m.WEIGHT_TITLE + m.WEIGHT_YEAR < MATCH_CONFIDENCE_THRESHOLD


class TestExtractYear:
    def test_finds_a_year(self):
        assert m.extract_year("Smith J. A paper. Journal. 2019. 4:112-118.") == 2019

    def test_takes_the_first_plausible_year(self):
        """A later 4-digit number is more often a page range or volume."""
        assert m.extract_year("Smith J. A paper. 2019. pages 2020-2031.") == 2019

    def test_ignores_a_page_range_that_looks_like_a_year(self):
        assert m.extract_year("Smith J. A paper. Journal 4:1120-1128.") is None

    def test_no_year(self):
        assert m.extract_year("Smith J. A paper with no date.") is None

    def test_empty(self):
        assert m.extract_year("") is None


class TestExtractSurnames:
    def test_picks_up_author_surnames(self):
        names = m.extract_surnames("Wang Zhen, Kumar Rajesh. A paper. 2019.")
        assert "wang" in names
        assert "kumar" in names

    def test_excludes_venue_and_publisher_words(self):
        """Without the exclusion list these dominate the set and the overlap
        term becomes noise rather than signal."""
        names = m.extract_surnames(
            "Smith J. A paper. International Journal of Science. Springer. 2019."
        )
        assert "journal" not in names
        assert "springer" not in names
        assert "international" not in names
        assert "smith" in names

    def test_only_scans_the_head_of_the_reference(self):
        """Capitalised words from a long title must not be read as authors."""
        long_head = "Smith J. " + "x" * 200
        names = m.extract_surnames(long_head + " Bloggs Hypothesis")
        assert "bloggs" not in names

    def test_folds_accents(self):
        assert "munoz" in m.extract_surnames("Muñoz R. A paper. 2019.")

    def test_keeps_hyphenated_surnames(self):
        assert "smith-jones" in m.extract_surnames("Smith-Jones A. A paper. 2019.")

    def test_keeps_two_letter_surnames(self):
        """Wu, Li, Xu, Ma, Ye and Oh are surnames. A three-letter floor drops
        every one of them, which would make references with East Asian
        authorship the hardest in the corpus to verify — a bias in the
        matcher, not in the data."""
        names = m.extract_surnames("Wu Q, Li X, Xu Y. A paper. 2019.")
        assert {"wu", "li", "xu"} <= names

    def test_drops_bare_initials(self):
        """An initial is not a surname. The pattern needs a lower-case letter
        after the capital, so "Q" and "X" never qualify."""
        names = m.extract_surnames("Wu Q, Li X. A paper. 2019.")
        assert "q" not in names
        assert "x" not in names


class TestAuthorRegion:
    """Where the author list stops.

    A fixed window cannot find it, and getting it wrong is not cosmetic: every
    title word admitted here enlarges the Jaccard union and shrinks the author
    term toward zero, which held the whole fuzzy path below its threshold.
    """

    def test_vancouver_surname_first(self):
        assert m.author_region(
            "Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation. 2020."
        ) == "Wang Z, Wu Q."

    def test_apa_stops_at_the_parenthesised_year(self):
        assert m.author_region(
            "Wang, Z., & Wu, Q. (2020). Automatic evaluation. Microprocessors."
        ).strip() == "Wang, Z., & Wu, Q."

    def test_ieee_stops_at_the_quoted_title(self):
        assert m.author_region(
            'Z. Wang and Q. Wu, "Automatic evaluation," Microprocessors, 2020.'
        ).strip() == "Z. Wang and Q. Wu,"

    def test_initial_first_style_keeps_the_trailing_surname(self):
        """"Z. Wang" puts the surname AFTER the period, so cutting at the
        period alone discards the name being looked for."""
        assert "Wu" in m.author_region(
            "Z. Wang and Q. Wu. Automatic evaluation of pronunciation. 2020."
        )

    def test_surname_first_style_does_not_reach_into_the_title(self):
        """The mirror of the case above: in "Smith J." the surname is already
        inside the region, and reaching further takes the title's first word."""
        assert m.author_region(
            "Smith J. Analysis of DNA damage in cells. Nature. 2021."
        ) == "Smith J."

    def test_many_authors_are_all_kept(self):
        region = m.author_region(
            "Wang Z, Wu Q, Kumar R, Patel S. A paper about things. 2019."
        )
        assert region == "Wang Z, Wu Q, Kumar R, Patel S."

    def test_falls_back_to_the_window_when_no_boundary_is_found(self):
        """Full given names with no initials and no parenthesised year give
        nothing to cut on. The fallback is the old behaviour: noisier, which
        lowers confidence, which resolves to UNVERIFIABLE rather than to a
        wrong match."""
        text = ("Kumar Rajesh, Patel Suresh. Groundwater quality assessment. "
                "Indian Journal of Environment, 2016.")
        region = m.author_region(text, max_chars=140)
        assert region == text
        assert {"kumar", "patel"} <= m.extract_surnames(text)

    def test_empty(self):
        assert m.author_region("") == ""


class TestTitleSimilarity:
    def test_identical_title_scores_one(self):
        title = "Automatic evaluation of Mandarin pronunciation"
        assert m.title_similarity(title, title) == pytest.approx(1.0)

    def test_title_embedded_in_a_full_reference_still_scores_high(self):
        """THE reason token_set_ratio is used: the reference string carries
        authors, venue and year around the title, and a plain character ratio
        is dominated by the parts that are not the title."""
        score = m.title_similarity(
            "Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation. "
            "Microprocessors and Microsystems. 2020;77:103534.",
            "Automatic evaluation of Mandarin pronunciation",
        )
        assert score > 0.95

    def test_word_order_does_not_matter(self):
        assert m.title_similarity(
            "evaluation automatic of Mandarin pronunciation",
            "Automatic evaluation of Mandarin pronunciation",
        ) > 0.95

    def test_unrelated_titles_score_low(self):
        assert m.title_similarity(
            "Groundwater arsenic contamination in West Bengal",
            "Automatic evaluation of Mandarin pronunciation",
        ) < 0.5

    def test_empty_inputs(self):
        assert m.title_similarity("", "A title") == 0.0
        assert m.title_similarity("A reference", "") == 0.0

    def test_punctuation_does_not_cost_an_exact_match(self):
        """token_set_ratio compares tokens verbatim, so a period glued to the
        title's last word makes it a different token. Every real reference has
        one, so comparing raw text scored an exact title at 0.82 — a 0.10 loss
        on the heaviest component, on every reference at once."""
        assert m.title_similarity(
            "Wang Z. Automatic evaluation of Mandarin pronunciation. 2020.",
            "Automatic evaluation of Mandarin pronunciation",
        ) == pytest.approx(1.0)

    def test_case_does_not_matter(self):
        assert m.title_similarity(
            "AUTOMATIC EVALUATION OF MANDARIN PRONUNCIATION",
            "Automatic evaluation of Mandarin pronunciation",
        ) == pytest.approx(1.0)

    def test_accents_do_not_cost_a_match(self):
        assert m.title_similarity(
            "Efectos del cambio climatico en la agricultura",
            "Efectos del cambio climático en la agricultura",
        ) == pytest.approx(1.0)

    def test_normalise_for_compare_strips_punctuation_and_case(self):
        assert m.normalise_for_compare(
            "Automatic Evaluation, of Mandarin-pronunciation; 2020."
        ) == "automatic evaluation of mandarin pronunciation 2020"


class TestAuthorOverlap:
    def test_full_overlap(self):
        assert m.author_overlap({"wang", "wu"}, ["Zhen Wang", "Qian Wu"]) == 1.0

    def test_partial_overlap_is_jaccard(self):
        # intersection {wang} = 1, union {wang, wu, kumar} = 3
        assert m.author_overlap({"wang", "kumar"},
                                ["Zhen Wang", "Qian Wu"]) == pytest.approx(1 / 3)

    def test_no_overlap(self):
        assert m.author_overlap({"smith"}, ["Zhen Wang"]) == 0.0

    def test_empty_either_side_scores_zero_not_one(self):
        """The corpus has few authorship rows populated. Scoring an absence of
        evidence as agreement would inflate confidence on exactly the matches
        we know least about."""
        assert m.author_overlap(set(), ["Zhen Wang"]) == 0.0
        assert m.author_overlap({"wang"}, []) == 0.0

    def test_compares_on_the_last_token_of_a_display_name(self):
        assert m.author_overlap({"kumar"}, ["Rajesh Kumar"]) == 1.0

    def test_folds_accents_on_the_candidate_side(self):
        assert m.author_overlap({"munoz"}, ["Ricardo Muñoz"]) == 1.0


class TestYearProximity:
    @pytest.mark.parametrize("ref,cand,expected", [
        (2019, 2019, 1.0),
        (2019, 2020, 0.5),   # online-first vs print straddles a year boundary
        (2020, 2019, 0.5),
        (2019, 2021, 0.0),
        (2019, None, 0.0),
        (None, 2019, 0.0),
        (None, None, 0.0),
    ])
    def test_bands(self, ref, cand, expected):
        assert m.year_proximity(ref, cand) == expected


class TestScoreCandidate:
    def test_arithmetic_is_the_documented_formula(self):
        confidence, parts = m.score_candidate(
            "Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation. 2020.",
            {"title": "Automatic evaluation of Mandarin pronunciation",
             "pub_year": 2020},
            candidate_authors=["Zhen Wang", "Qian Wu"],
        )
        expected = (
            m.WEIGHT_TITLE * parts["title_similarity"]
            + m.WEIGHT_AUTHORS * parts["author_overlap"]
            + m.WEIGHT_YEAR * parts["year_proximity"]
        )
        assert confidence == pytest.approx(expected, abs=0.002)

    def test_a_strong_match_on_all_three_components_clears_the_threshold(self):
        confidence, _ = m.score_candidate(
            "Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation. "
            "Microprocessors and Microsystems. 2020.",
            {"title": "Automatic evaluation of Mandarin pronunciation",
             "pub_year": 2020},
            candidate_authors=["Zhen Wang", "Qian Wu"],
        )
        assert confidence >= MATCH_CONFIDENCE_THRESHOLD

    def test_right_title_wrong_year_falls_below_the_threshold(self):
        confidence, parts = m.score_candidate(
            "Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation. 2015.",
            {"title": "Automatic evaluation of Mandarin pronunciation",
             "pub_year": 2020},
            candidate_authors=["Zhen Wang", "Qian Wu"],
        )
        assert parts["year_proximity"] == 0.0
        assert confidence < MATCH_CONFIDENCE_THRESHOLD

    def test_no_author_data_leaves_a_title_and_year_match_short(self):
        """The common corpus case, and it resolves to UNVERIFIABLE by design."""
        confidence, parts = m.score_candidate(
            "Automatic evaluation of Mandarin pronunciation. 2020.",
            {"title": "Automatic evaluation of Mandarin pronunciation",
             "pub_year": 2020},
            candidate_authors=[],
        )
        assert parts["author_overlap"] == 0.0
        assert confidence < MATCH_CONFIDENCE_THRESHOLD

    def test_components_are_reported_for_explanation(self):
        _, parts = m.score_candidate("Smith J. A paper. 2019.",
                                     {"title": "A paper", "pub_year": 2019})
        assert set(parts) == {"title_similarity", "author_overlap",
                              "year_proximity"}

    def test_missing_candidate_fields_do_not_raise(self):
        confidence, _ = m.score_candidate("Smith J. A paper. 2019.", {})
        assert 0.0 <= confidence <= 1.0

    @pytest.mark.parametrize("reference,style", [
        ("Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation. "
         "Microprocessors and Microsystems. 2020;77:103534.", "Vancouver"),
        ("Wang, Z., & Wu, Q. (2020). Automatic evaluation of Mandarin "
         "pronunciation. Microprocessors and Microsystems, 77, 103534.", "APA"),
        ('Z. Wang and Q. Wu, "Automatic evaluation of Mandarin '
         'pronunciation," Microprocessors, 2020.', "IEEE quoted"),
        ("Z. Wang and Q. Wu. Automatic evaluation of Mandarin "
         "pronunciation. Microprocessors. 2020.", "IEEE plain"),
    ])
    def test_the_fuzzy_path_is_reachable_in_every_common_style(
        self, reference, style
    ):
        """The regression guard for this whole component.

        A correct title, year and author list must clear 0.820, or the fuzzy
        branch of the cascade can never fire and only DOI-bearing references
        are ever matched. It previously could not: title and venue words
        leaked into the surname set and the author term collapsed, capping
        every style at roughly 0.75.
        """
        confidence, parts = m.score_candidate(
            reference,
            {"title": "Automatic evaluation of Mandarin pronunciation",
             "pub_year": 2020},
            candidate_authors=["Zhen Wang", "Qian Wu"],
        )
        assert confidence >= MATCH_CONFIDENCE_THRESHOLD, (
            f"{style} scored {confidence} with parts {parts}"
        )

    def test_accented_authorship_is_not_penalised(self):
        """The same reference with and without accents must score the same.
        Before folding ran ahead of the surname pattern, accented names were
        extracted as nothing at all, so the author term went to zero and the
        reference fell to UNVERIFIABLE purely for being non-English."""
        candidate = {"title": "Un estudio de la quimica del suelo",
                     "pub_year": 2019}
        authors = ["Ricardo Muñoz", "Jose García"]
        accented, _ = m.score_candidate(
            "Muñoz R, García J. Un estudio de la quimica del suelo. 2019.",
            candidate, candidate_authors=authors)
        folded, _ = m.score_candidate(
            "Munoz R, Garcia J. Un estudio de la quimica del suelo. 2019.",
            candidate, candidate_authors=authors)
        assert accented == folded


class TestMatchResult:
    def test_doi_exact_is_confident(self):
        r = m.MatchResult(paper_id=1, confidence=1.0, method=m.MatchMethod.DOI_EXACT)
        assert r.is_confident is True
        assert r.needs_review is False

    def test_exactly_at_the_threshold_is_confident(self):
        """>= not >. The boundary is documented as inclusive, and leaving it
        ambiguous would make the 0.820 figure meaningless."""
        r = m.MatchResult(paper_id=1, confidence=0.820,
                          method=m.MatchMethod.FUZZY_TITLE)
        assert r.is_confident is True

    def test_just_below_the_threshold_needs_review(self):
        r = m.MatchResult(paper_id=1, confidence=0.819,
                          method=m.MatchMethod.FUZZY_TITLE)
        assert r.is_confident is False
        assert r.needs_review is True

    def test_unmatched_is_neither_confident_nor_reviewable(self):
        r = m.MatchResult.unmatched()
        assert r.paper_id is None
        assert r.confidence is None
        assert r.is_confident is False
        assert r.needs_review is False

    def test_method_constants_cover_the_enum(self):
        """These strings are written into submission_reference.match_method,
        which is an ENUM — a typo here is a database error at submission time."""
        assert {m.MatchMethod.DOI_EXACT, m.MatchMethod.CROSSREF_BIBLIO,
                m.MatchMethod.S2_TITLE, m.MatchMethod.FUZZY_TITLE,
                m.MatchMethod.NONE} == {
            "doi_exact", "crossref_biblio", "s2_title", "fuzzy_title", "none"}


class TestDoiExtractionFromProse:
    """`first_doi` feeds the top of the cascade, so a DOI it fails to see costs
    an exact free match and a DOI it mis-reads costs a wrong one."""

    def test_finds_a_bare_doi(self):
        assert first_doi("Smith J. A paper. doi:10.1234/abc123") == "10.1234/abc123"

    def test_finds_a_doi_in_a_url(self):
        assert first_doi(
            "Smith J. A paper. https://doi.org/10.1016/j.micpro.2020.103534"
        ) == "10.1016/j.micpro.2020.103534"

    def test_takes_the_first_of_several(self):
        """A reference to a retracted paper often carries the article's DOI
        followed by the retraction notice's. The first is the work cited; the
        second describes its withdrawal, and matching on it would attach the
        report to the notice rather than to the paper."""
        assert first_doi(
            "Smith J. A paper. doi:10.1234/original. "
            "Retraction in: doi:10.1234/notice"
        ) == "10.1234/original"

    def test_extracts_all_of_them(self):
        assert extract_dois(
            "doi:10.1234/aaa and also 10.5678/bbb"
        ) == ["10.1234/aaa", "10.5678/bbb"]

    def test_no_doi(self):
        assert first_doi("Smith J. A paper. Journal of Things. 2019.") is None
        assert extract_dois("No identifier here") == []

    def test_requires_a_plausible_registrant_code(self):
        """10.1/x is not a DOI — the registrant needs 4 to 9 digits."""
        assert first_doi("see 10.1/abc") is None

    def test_strips_trailing_sentence_punctuation(self):
        assert first_doi("A paper, doi:10.1234/abc.") == "10.1234/abc"

    def test_empty_and_none(self):
        assert first_doi("") is None
        assert first_doi(None) is None


# ---------------------------------------------------------------------------
# The cascade, against a fake repository
# ---------------------------------------------------------------------------

class _FakeRepo:
    """Stands in for paper_repo so the cascade's ORDER can be tested without a
    database. The order is the point: local before remote (docs/03 §4.2 rule 3)
    is what lets the pipeline run offline."""

    def __init__(self, *, by_doi=None, by_title=None, authors=None):
        self._by_doi = by_doi or {}
        self._by_title = by_title or []
        self._authors = authors or {}
        self.calls: list[str] = []

    def find_by_doi(self, conn, doi):
        self.calls.append(f"find_by_doi:{doi}")
        return self._by_doi.get(doi)

    def search_by_title(self, conn, text):
        self.calls.append("search_by_title")
        return list(self._by_title)

    def authors_for_papers(self, conn, paper_ids):
        self.calls.append("authors_for_papers")
        return dict(self._authors)

    def ingest_paper(self, conn, *, doi=None, openalex_id=None, title=None,
                     pub_year=None, venue_name=None, venue_issn=None, article_type=None):
        self.calls.append(f"ingest_paper:{doi}")
        new_id = len(self._by_doi) + 100
        row = {"paper_id": new_id, "doi": doi, "title": title, "pub_year": pub_year,
               "openalex_id": openalex_id, "venue_name": venue_name}
        if doi:
            self._by_doi[doi] = row
        return new_id


@pytest.fixture
def fake_repo(monkeypatch):
    def install(**kwargs):
        repo = _FakeRepo(**kwargs)
        monkeypatch.setattr("app.repositories.paper_repo.find_by_doi",
                            repo.find_by_doi)
        monkeypatch.setattr("app.repositories.paper_repo.search_by_title",
                            repo.search_by_title)
        monkeypatch.setattr("app.repositories.paper_repo.authors_for_papers",
                            repo.authors_for_papers)
        monkeypatch.setattr("app.repositories.paper_repo.ingest_paper",
                            repo.ingest_paper)
        return repo
    return install


class TestCascade:
    def test_doi_resolves_locally_without_touching_title_search(self, fake_repo):
        repo = fake_repo(by_doi={
            "10.1234/abc": {"paper_id": 7, "title": "A paper", "doi": "10.1234/abc"}
        })
        result = m.ReferenceMatcher(conn=None).match(
            "Smith J. A paper. 2019. doi:10.1234/abc"
        )
        assert result.paper_id == 7
        assert result.confidence == 1.00
        assert result.method == m.MatchMethod.DOI_EXACT
        assert "search_by_title" not in repo.calls

    def test_an_unknown_doi_falls_through_to_title_matching(self, fake_repo):
        """A DOI we have never seen is a paper outside the corpus, not a
        failure — the same work may still be findable by title."""
        repo = fake_repo(
            by_doi={},
            by_title=[{"paper_id": 9,
                       "title": "Automatic evaluation of Mandarin pronunciation",
                       "doi": "10.9999/x", "pub_year": 2020}],
            authors={9: ["Zhen Wang", "Qian Wu"]},
        )
        result = m.ReferenceMatcher(conn=None).match(
            "Wang Z, Wu Q. Automatic evaluation of Mandarin pronunciation. "
            "2020. doi:10.1234/notinourdb"
        )
        assert "search_by_title" in repo.calls
        assert result.paper_id == 9
        assert result.method == m.MatchMethod.FUZZY_TITLE

    def test_picks_the_highest_scoring_candidate(self, fake_repo):
        fake_repo(
            by_title=[
                {"paper_id": 1, "title": "Something entirely different",
                 "pub_year": 1999},
                {"paper_id": 2,
                 "title": "Automatic evaluation of Mandarin pronunciation",
                 "pub_year": 2020},
            ],
            authors={2: ["Zhen Wang"]},
        )
        result = m.ReferenceMatcher(conn=None).match(
            "Wang Z. Automatic evaluation of Mandarin pronunciation. 2020."
        )
        assert result.paper_id == 2

    def test_a_weak_match_is_returned_but_not_confident(self, fake_repo):
        """Returning the suspected paper is more useful than "no match" — the
        report can then say WHICH paper we suspected and why we would not
        assert it."""
        fake_repo(by_title=[{"paper_id": 3,
                             "title": "Automatic evaluation of pronunciation",
                             "pub_year": 1990}])
        matcher = m.ReferenceMatcher(conn=None)
        result = matcher.match(
            "Someone. Automatic evaluation of pronunciation. 2020."
        )
        assert result.paper_id == 3
        assert result.is_confident is False
        assert matcher.stats["low_confidence"] == 1

    def test_no_candidates_at_all_is_unmatched(self, fake_repo):
        fake_repo(by_title=[])
        matcher = m.ReferenceMatcher(conn=None)
        result = matcher.match("Nobody. Nothing. 1899.")
        assert result.paper_id is None
        assert result.method == m.MatchMethod.NONE
        assert matcher.stats["unmatched"] == 1

    def test_crossref_is_never_called_when_absent(self, fake_repo):
        """DEMO_MODE passes no client. The cascade must then complete on local
        data rather than raising — offline is a supported mode, not an error."""
        fake_repo(by_title=[])
        matcher = m.ReferenceMatcher(conn=None, crossref_client=None)
        assert matcher.match("Nobody. Nothing. 1899.").paper_id is None

    def test_a_failing_crossref_does_not_fail_the_reference(self, fake_repo):
        """docs/03 §6: one flaky upstream degrades coverage, it does not break
        a submission."""
        fake_repo(by_title=[])

        class Exploding:
            def query_bibliographic(self, text, rows=3):
                raise RuntimeError("upstream 503")

        matcher = m.ReferenceMatcher(conn=None, crossref_client=Exploding())
        result = matcher.match("Smith J. A paper. 2019.")
        assert result.paper_id is None

    def test_a_crossref_hit_must_still_resolve_locally(self, fake_repo):
        """A remote candidate is not a match on its own: report_item needs a
        local paper_id, so the foreign key stays honest."""
        fake_repo(by_title=[], by_doi={})

        class Work:
            doi = "10.1234/remote"
            title = "Automatic evaluation of Mandarin pronunciation"
            publication_year = 2020
            author_surnames = ["Wang"]

        class Client:
            def query_bibliographic(self, text, rows=3):
                return [Work()]

        matcher = m.ReferenceMatcher(conn=None, crossref_client=Client())
        result = matcher.match(
            "Wang Z. Automatic evaluation of Mandarin pronunciation. 2020."
        )
        assert result.paper_id is None

    def test_stats_are_tallied_for_the_pipeline_summary(self, fake_repo):
        fake_repo(by_doi={"10.1234/a": {"paper_id": 1, "title": "t",
                                        "doi": "10.1234/a"}},
                  by_title=[])
        matcher = m.ReferenceMatcher(conn=None)
        matcher.match("A. A paper. 2019. doi:10.1234/a")
        matcher.match("B. Another paper nobody has. 2019.")
        assert matcher.stats["doi_exact"] == 1
        assert matcher.stats["unmatched"] == 1


class TestUpstreamResolutionRegression:
    """Regression tests verifying upstream DOI resolution and candidate ingestion."""

    def test_upstream_doi_resolves_and_ingests_exact(self, fake_repo):
        repo = fake_repo(by_doi={}, by_title=[])

        class FakeWork:
            doi = "10.1371/journal.pone.0211234"
            openalex_id = "W12345"
            title = "Statistical methods"
            publication_year = 2019
            venue_name = "PLOS ONE"
            venue_issn_l = "1932-6203"
            work_type = "journal-article"

        class FakeOpenAlex:
            def get_work_by_doi(self, doi):
                return FakeWork() if doi == "10.1371/journal.pone.0211234" else None

        matcher = m.ReferenceMatcher(conn=object(), openalex_client=FakeOpenAlex())
        result = matcher.match("Bland JM. Statistical methods. 10.1371/journal.pone.0211234")
        assert result.paper_id is not None
        assert result.confidence == 1.00
        assert result.method == m.MatchMethod.DOI_EXACT
        assert "ingest_paper:10.1371/journal.pone.0211234" in repo.calls

    def test_crossref_fallback_when_openalex_fails(self, fake_repo):
        repo = fake_repo(by_doi={}, by_title=[])

        class FailingOpenAlex:
            def get_work_by_doi(self, doi):
                raise RuntimeError("503 upstream error")

        class WorkingCrossrefWork:
            doi = "10.1016/j.test.2020"
            title = "Test Paper"
            publication_year = 2020
            venue_name = "Test Journal"
            venue_issn = "0000-0000"
            work_type = "journal-article"

        class WorkingCrossref:
            def get_work(self, doi):
                return WorkingCrossrefWork()

        matcher = m.ReferenceMatcher(
            conn=object(),
            openalex_client=FailingOpenAlex(),
            crossref_client=WorkingCrossref()
        )
        result = matcher.match("Smith. Test Paper. 2020. doi:10.1016/j.test.2020")
        assert result.paper_id is not None
        assert result.confidence == 1.00
        assert result.method == m.MatchMethod.DOI_EXACT
        assert "ingest_paper:10.1016/j.test.2020" in repo.calls

    def test_unresolvable_unknown_doi_does_not_falsely_match_clean(self, fake_repo):
        fake_repo(by_doi={}, by_title=[])

        class NotFoundOpenAlex:
            def get_work_by_doi(self, doi):
                return None

        class NotFoundCrossref:
            def get_work(self, doi):
                return None
            def query_bibliographic(self, text, rows=3):
                return []

        matcher = m.ReferenceMatcher(
            conn=object(),
            openalex_client=NotFoundOpenAlex(),
            crossref_client=NotFoundCrossref()
        )
        result = matcher.match("Fake Author. Fake Title. 2024. doi:10.9999/does.not.exist")
        assert result.paper_id is None
        assert result.is_confident is False
        assert result.method == m.MatchMethod.NONE

    def test_short_non_citation_label_without_doi_stays_unmatched(self, fake_repo):
        fake_repo(by_doi={}, by_title=[{
            "paper_id": 93876,
            "title": "The Reference Question–Where Has Reference Been? Where Is Reference Going?",
            "doi": "10.1300/j120v48n02_04",
            "pub_year": 2007,
        }])
        result = m.ReferenceMatcher(conn=None).match("**Reference 4**")
        assert result.paper_id is None
        assert result.method == m.MatchMethod.NONE

    def test_publisher_download_boilerplate_does_not_corrupt_year_or_score(self):
        dirty = (
            'J. A. Fredricks, P. C. Blumenfeld, and A. H. Paris, '
            '"School engagement: Potential of the concept, state of the evidence," '
            'Rev. Educ. Res., vol. 74, no. 1, pp. 59–109, 2004. '
            'Authorized licensed use limited to: R V College of Engineering. '
            'Downloaded on October 13,2026 at 05:47:54 UTC from IEEE Xplore. '
            'Restrictions apply. XIE et al.: MULTIMODAL LATENT TEMPORAL MODELING 33'
        )
        assert m.extract_year(dirty) == 2004
        conf, parts = m.score_candidate(
            dirty,
            {"title": "School Engagement: Potential of the Concept, State of the Evidence", "pub_year": 2004},
            candidate_authors=["J. A. Fredricks", "P. C. Blumenfeld", "A. H. Paris"],
        )
        assert parts["year_proximity"] == 1.0
        assert parts["title_similarity"] == 1.0
        assert conf >= 0.820

    def test_two_stage_multi_field_confirms_without_year_and_keeps_stage2_independent(self):
        from app.integrity.scoring import RETRACTED, UNVERIFIABLE, gate_verdict_on_match
        from app.integrity.waterfall import RetractionWaterfall

        # Stage 1: Title + all 3 authors + abbreviated journal "Rev. Educ. Res." confirm identity even if year is missing
        ref_no_year = (
            'J. A. Fredricks, P. C. Blumenfeld, and A. H. Paris, '
            '"School engagement: Potential of the concept, state of the evidence," '
            'Rev. Educ. Res., vol. 74, no. 1, pp. 59-109.'
        )
        cand = {
            "title": "School Engagement: Potential of the Concept, State of the Evidence",
            "pub_year": 2004,
            "doi": "10.3102/00346543074001059",
            "venue_name": "Review of Educational Research",
        }
        confirmed, conf, parts = m.confirm_identity_multi_field(
            ref_no_year, cand, candidate_authors=["J. A. Fredricks", "P. C. Blumenfeld", "A. H. Paris"],
        )
        assert confirmed is True
        assert conf >= 0.820
        assert parts.get("multi_field_confirmed") == 1.0

        # Stage 2: Identity confirmation NEVER auto-produces CLEAN when sources have no record
        wf_empty = RetractionWaterfall()
        res_empty = wf_empty.check("10.3102/00346543074001059", skip_upstreams=True)
        assert gate_verdict_on_match(res_empty.verdict, conf) == UNVERIFIABLE

        # Stage 2: Known retracted paper confirmed at Stage 1 becomes RETRACTED
        res_ret = wf_empty.check(
            "10.3102/00346543074001059",
            mirror_notices=[{"nature": "Retraction", "notice_doi": "10.1/ret", "reasons": "Data error"}],
            skip_upstreams=True,
        )
        assert gate_verdict_on_match(res_ret.verdict, conf) == RETRACTED

    def test_ambiguous_or_wrong_author_paper_is_not_confirmed_by_multi_field(self):
        confirmed, conf, _ = m.confirm_identity_multi_field(
            'X. WrongAuthor, "School engagement: Potential of the concept, state of the evidence," 2004.',
            {"title": "School Engagement: Potential of the Concept, State of the Evidence", "pub_year": 2004},
            candidate_authors=["J. A. Fredricks", "P. C. Blumenfeld", "A. H. Paris"],
        )
        assert confirmed is False
        assert conf < 0.820

    def test_preprint_to_journal_year_gap_confirms_identity_without_lowering_threshold(self):
        ref = (
            "Yuxuan Wang, Haixu Wu, Jiaxiang Dong, Yong Liu, Mingsheng Long, Jianmin Wang. "
            "Deep Time Series Models: A Comprehensive Survey and Benchmark. 2024. arXiv:2407.13278."
        )
        cand = {
            "title": "Deep Time Series Models: A Comprehensive Survey and Benchmark",
            "pub_year": 2026,
            "doi": "10.1109/tpami.2026.3690845",
            "venue_name": "IEEE Transactions on Pattern Analysis and Machine Intelligence",
        }
        authors = [
            "Yuxuan Wang",
            "Haixu Wu",
            "Jiaxiang Dong",
            "Yong Liu",
            "Mingsheng Long",
            "Jianmin Wang",
        ]
        confirmed, conf, parts = m.confirm_identity_multi_field(
            ref, cand, candidate_authors=authors,
        )
        assert confirmed is True
        assert conf >= 0.900
        assert parts.get("preprint_to_journal") == 1.0

    def test_non_preprint_large_year_mismatch_is_not_promoted(self):
        ref = 'J. A. Fredricks, P. C. Blumenfeld, and A. H. Paris, "School engagement: Potential of the concept, state of the evidence," 2018.'
        cand = {
            "title": "School Engagement: Potential of the Concept, State of the Evidence",
            "pub_year": 2004,
            "doi": "10.3102/00346543074001059",
            "venue_name": "Review of Educational Research",
        }
        confirmed, conf, parts = m.confirm_identity_multi_field(
            ref, cand, candidate_authors=["J. A. Fredricks", "P. C. Blumenfeld", "A. H. Paris"],
        )
        assert confirmed is False
        assert conf < 0.820
        assert "preprint_to_journal" not in parts

    def test_matcher_resolves_arxiv_identifier_to_published_journal_doi(self):
        from unittest.mock import MagicMock, patch

        ref = (
            "Yuxuan Wang, Haixu Wu, Jiaxiang Dong, Yong Liu, Mingsheng Long, Jianmin Wang. "
            "Deep Time Series Models: A Comprehensive Survey and Benchmark. 2024. arXiv:2407.13278."
        )
        published_paper = {
            "paper_id": 901,
            "doi": "10.1109/tpami.2026.3690845",
            "title": "Deep Time Series Models: A Comprehensive Survey and Benchmark",
            "pub_year": 2026,
            "venue_name": "IEEE Transactions on Pattern Analysis and Machine Intelligence",
        }

        oa_work = MagicMock()
        oa_work.doi = "10.1109/tpami.2026.3690845"
        oa_work.openalex_id = "https://openalex.org/W123456"
        oa_work.title = published_paper["title"]
        oa_work.publication_year = 2026
        oa_work.venue_name = published_paper["venue_name"]
        oa_work.venue_issn_l = "0162-8828"
        oa_work.work_type = "article"

        oa_client = MagicMock()
        oa_client.get_work_by_doi.return_value = oa_work

        matcher = m.ReferenceMatcher(conn=MagicMock(), openalex_client=oa_client)
        with patch("app.repositories.paper_repo.find_by_doi", side_effect=[None, published_paper]), \
             patch("app.repositories.paper_repo.ingest_paper", return_value=901):
            result = matcher.match(ref)

        oa_client.get_work_by_doi.assert_called_once_with("10.48550/arxiv.2407.13278")
        assert result.paper_id == 901
        assert result.candidate_doi == "10.1109/tpami.2026.3690845"
        assert result.confidence == m.DOI_EXACT_CONFIDENCE
        assert result.method == m.MatchMethod.DOI_EXACT

    def test_short_generic_phrase_cannot_match_long_quoted_title(self):
        ref = (
            'G. Zhao et al., "A Diffusion-Based Cognitive Diagnosis Framework for '
            'Robust Learner Assessment," IEEE Transactions on Learning Technologies, 2024.'
        )
        bad_cand = {
            "title": "Learner Assessment",
            "pub_year": 2024,
            "doi": "10.1007/978-3-031-81265-1_10",
            "article_type": "book-chapter",
        }
        confirmed, conf, parts = m.confirm_identity_multi_field(
            ref, bad_cand, candidate_authors=["Other Author"],
        )
        assert confirmed is False
        assert parts["title_similarity"] < 0.25
        assert parts.get("author_conflict") == 1.0
        assert parts.get("venue_conflict") == 1.0
        assert conf < 0.20

    def test_same_authors_different_title_is_rejected(self):
        ref = (
            'G. Zhao et al., "A Diffusion-Based Cognitive Diagnosis Framework for '
            'Robust Learner Assessment," IEEE Transactions on Learning Technologies, 2024.'
        )
        other_paper = {
            "title": "Unrelated Graph Neural Network for Molecular Property Prediction",
            "pub_year": 2024,
            "doi": "10.1109/tlt.2024.0000001",
            "venue_name": "IEEE Transactions on Learning Technologies",
        }
        confirmed, conf, parts = m.confirm_identity_multi_field(
            ref, other_paper, candidate_authors=["Zhao", "Huang", "Zhuang"],
        )
        assert confirmed is False
        assert parts["title_similarity"] < 0.45
        assert conf < 0.820

    def test_crossref_ranks_candidates_and_rejects_unrelated_book_chapter(self):
        from unittest.mock import MagicMock, patch

        ref = (
            'G. Zhao et al., "A Diffusion-Based Cognitive Diagnosis Framework for '
            'Robust Learner Assessment," IEEE Transactions on Learning Technologies, 2024.'
        )
        bad_work = MagicMock(
            doi="10.1007/978-3-031-81265-1_10",
            title="Learner Assessment",
            publication_year=2024,
            venue_name="Lecture Notes in Computer Science",
            venue_issn=None,
            work_type="book-chapter",
            author_surnames=["Other"],
        )
        good_work = MagicMock(
            doi="10.1109/tlt.2024.3492214",
            title="A Diffusion-Based Cognitive Diagnosis Framework for Robust Learner Assessment",
            publication_year=2024,
            venue_name="IEEE Transactions on Learning Technologies",
            venue_issn="1939-1382",
            work_type="journal-article",
            author_surnames=["Zhao", "Huang", "Zhuang", "Bi", "Wang", "Wang", "Ma", "Zhao"],
        )
        cr_client = MagicMock()
        cr_client.query_title.return_value = [bad_work, good_work]

        good_row = {
            "paper_id": 902,
            "doi": "10.1109/tlt.2024.3492214",
            "title": good_work.title,
            "pub_year": 2024,
            "venue_name": good_work.venue_name,
        }
        ingested_dois = []

        def fake_ingest(conn, **kwargs):
            ingested_dois.append(kwargs.get("doi"))
            return 902

        matcher = m.ReferenceMatcher(conn=MagicMock(), crossref_client=cr_client)
        with patch("app.repositories.paper_repo.find_by_doi", side_effect=[None, good_row]), \
             patch("app.repositories.paper_repo.ingest_paper", side_effect=fake_ingest):
            result = matcher.match(ref)

        assert result.paper_id == 902
        assert result.candidate_doi == "10.1109/tlt.2024.3492214"
        assert result.confidence >= 0.820
        assert ingested_dois == ["10.1109/tlt.2024.3492214"]

