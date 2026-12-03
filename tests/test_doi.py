"""Tests for app/matching/doi.py.

The DOI normaliser is the single chokepoint every DOI passes through
(docs/15 §A1). A regression here would create duplicate paper rows that look
distinct to the unique index while being the same paper, which breaks every
retraction lookup against them. These tests are therefore deliberately dense.

Real DOIs below are taken from the Retraction Watch corpus and verified against
OpenAlex (docs/design/data-inspection.md §10.4) — not invented.
"""

from __future__ import annotations

import pytest

from app.matching.doi import is_valid_doi, normalise_doi


# ---------------------------------------------------------------------------
# Canonical form
# ---------------------------------------------------------------------------

class TestCanonicalForm:
    def test_already_canonical_is_unchanged(self):
        assert normalise_doi("10.1016/j.micpro.2020.103534") == "10.1016/j.micpro.2020.103534"

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("10.1002/JSC.2630", "10.1002/jsc.2630"),
            ("10.1111/COIN.12314", "10.1111/coin.12314"),
            ("10.1002/MGG3.1125", "10.1002/mgg3.1125"),
            ("10.1234/MiXeD.CaSe", "10.1234/mixed.case"),
        ],
    )
    def test_case_is_folded_to_lowercase(self, raw, expected):
        """The DOI spec declares the suffix case-insensitive; lowercase is canonical."""
        assert normalise_doi(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "  10.1234/abc  ",
            "\t10.1234/abc\n",
            "\n  10.1234/abc",
        ],
    )
    def test_surrounding_whitespace_is_stripped(self, raw):
        assert normalise_doi(raw) == "10.1234/abc"


# ---------------------------------------------------------------------------
# Prefix stripping
# ---------------------------------------------------------------------------

class TestPrefixStripping:
    @pytest.mark.parametrize(
        "raw",
        [
            "https://doi.org/10.1234/abc",
            "http://doi.org/10.1234/abc",
            "https://dx.doi.org/10.1234/abc",
            "http://dx.doi.org/10.1234/abc",
            "https://www.doi.org/10.1234/abc",
            "http://www.doi.org/10.1234/abc",
            "doi.org/10.1234/abc",
            "dx.doi.org/10.1234/abc",
            "www.doi.org/10.1234/abc",
        ],
    )
    def test_url_forms_are_stripped(self, raw):
        assert normalise_doi(raw) == "10.1234/abc"

    @pytest.mark.parametrize(
        "raw",
        [
            "doi:10.1234/abc",
            "DOI:10.1234/abc",
            "doi: 10.1234/abc",
            "DOI: 10.1234/abc",
            "doi 10.1234/abc",
            "Doi:  10.1234/abc",
        ],
    )
    def test_doi_scheme_prefix_is_stripped(self, raw):
        assert normalise_doi(raw) == "10.1234/abc"

    def test_url_and_scheme_combined(self):
        """Scraped reference lists really do produce this double-prefixed form."""
        assert normalise_doi("https://doi.org/doi:10.1234/abc") == "10.1234/abc"

    def test_uppercase_url_prefix(self):
        assert normalise_doi("HTTPS://DOI.ORG/10.1234/ABC") == "10.1234/abc"


# ---------------------------------------------------------------------------
# Trailing punctuation
# ---------------------------------------------------------------------------

class TestTrailingPunctuation:
    @pytest.mark.parametrize(
        "raw",
        [
            "10.1234/abc.",
            "10.1234/abc,",
            "10.1234/abc;",
            "10.1234/abc:",
            "10.1234/abc'",
            '10.1234/abc"',
            "10.1234/abc>",
            "10.1234/abc...",
            "10.1234/abc.,;",
        ],
    )
    def test_sentence_punctuation_is_stripped(self, raw):
        assert normalise_doi(raw) == "10.1234/abc"

    def test_unbalanced_closing_paren_is_stripped(self):
        """`(see 10.1234/abc)` — the paren is the citation's, not the DOI's."""
        assert normalise_doi("10.1234/abc)") == "10.1234/abc"

    def test_unbalanced_closing_bracket_is_stripped(self):
        assert normalise_doi("10.1234/abc]") == "10.1234/abc"

    def test_balanced_parens_are_preserved(self):
        """A DOI suffix may legitimately contain a balanced pair."""
        assert normalise_doi("10.1234/abc(2020)") == "10.1234/abc(2020)"

    def test_balanced_brackets_are_preserved(self):
        assert normalise_doi("10.1234/abc[1]") == "10.1234/abc[1]"

    def test_balanced_pair_followed_by_sentence_period(self):
        assert normalise_doi("10.1234/abc(2020).") == "10.1234/abc(2020)"

    def test_real_world_trailing_period(self):
        raw = "doi: 10.1016/j.micpro.2020.103534."
        assert normalise_doi(raw) == "10.1016/j.micpro.2020.103534"


# ---------------------------------------------------------------------------
# Missing-value markers — the three spellings found in the RW corpus
# ---------------------------------------------------------------------------

class TestMissingMarkers:
    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "unavailable",
            "Unavailable",
            "UNAVAILABLE",
            "  Unavailable  ",
            "not available",
            "n/a",
            "N/A",
            "na",
            "none",
            "None",
            "null",
            "NULL",
            "-",
            "--",
        ],
    )
    def test_missing_markers_return_none(self, raw):
        """RW spells 'no DOI' three ways; all must become NULL, never a string."""
        assert normalise_doi(raw) is None

    def test_none_input_returns_none(self):
        assert normalise_doi(None) is None

    def test_scheme_prefixed_missing_marker_returns_none(self):
        """`doi:unavailable` only reduces to a marker after the prefix strip."""
        assert normalise_doi("doi:unavailable") is None


# ---------------------------------------------------------------------------
# Shape validation
# ---------------------------------------------------------------------------

class TestShapeValidation:
    @pytest.mark.parametrize(
        "raw",
        [
            "not-a-doi",
            "10.1234",                 # no slash, no suffix
            "10.1234/",                # empty suffix
            "11.1234/abc",             # DOIs always start 10.
            "10.12/abc",               # registrant code too short
            "10.1234567890/abc",       # registrant code too long
            "abc/10.1234/def",         # leading junk
            "10.1234 /abc",            # space inside
            "http://example.com/page",
            "PMID: 12345678",
            "ISBN 978-3-16-148410-0",
        ],
    )
    def test_malformed_input_returns_none(self, raw):
        assert normalise_doi(raw) is None

    @pytest.mark.parametrize(
        "raw",
        [
            "10.1234/abc",
            "10.12345/abc",
            "10.123456789/abc",
            "10.1002/(sici)1097-0258(19970515)16:9<1041::aid-sim509>3.0.co;2-f",
        ],
    )
    def test_valid_shapes_are_accepted(self, raw):
        assert normalise_doi(raw) is not None

    def test_long_legacy_wiley_doi(self):
        """Old Wiley DOIs are gnarly but valid; the suffix must survive intact
        apart from the trailing `-f` not being eaten as punctuation."""
        raw = "10.1002/(SICI)1097-0258(19970515)16:9<1041::AID-SIM509>3.0.CO;2-F"
        result = normalise_doi(raw)
        assert result is not None
        assert result.startswith("10.1002/(sici)")
        assert result.endswith("2-f")


# ---------------------------------------------------------------------------
# Idempotency — explicitly required by docs/16 Phase 0 item 3
# ---------------------------------------------------------------------------

class TestIdempotency:
    @pytest.mark.parametrize(
        "raw",
        [
            "10.1234/abc",
            "https://doi.org/10.1234/ABC",
            "doi: 10.1016/j.micpro.2020.103534.",
            "10.1234/abc(2020).",
            "  DOI:10.1002/JSC.2630,  ",
            "10.1002/(SICI)1097-0258(19970515)16:9<1041::AID-SIM509>3.0.CO;2-F",
        ],
    )
    def test_normalising_twice_equals_normalising_once(self, raw):
        once = normalise_doi(raw)
        twice = normalise_doi(once)
        assert once == twice

    def test_idempotent_on_none_result(self):
        assert normalise_doi(normalise_doi("Unavailable")) is None


# ---------------------------------------------------------------------------
# is_valid_doi convenience wrapper
# ---------------------------------------------------------------------------

class TestIsValidDoi:
    def test_true_for_usable_doi(self):
        assert is_valid_doi("https://doi.org/10.1234/abc") is True

    @pytest.mark.parametrize("raw", ["Unavailable", "", None, "not-a-doi"])
    def test_false_for_unusable(self, raw):
        assert is_valid_doi(raw) is False


# ---------------------------------------------------------------------------
# Regression guard: distinct inputs for the SAME paper must collapse to one key
# ---------------------------------------------------------------------------

def test_all_surface_forms_of_one_doi_collapse_to_one_value():
    """This is the whole point of the module.

    If this test fails, the same paper enters the database as several rows, the
    unique index does not catch it, and retraction lookups silently miss.
    """
    surface_forms = [
        "10.1016/j.micpro.2020.103534",
        "10.1016/J.MICPRO.2020.103534",
        "https://doi.org/10.1016/j.micpro.2020.103534",
        "http://dx.doi.org/10.1016/j.micpro.2020.103534",
        "doi:10.1016/j.micpro.2020.103534",
        "DOI: 10.1016/j.micpro.2020.103534",
        "  10.1016/j.micpro.2020.103534.  ",
        "10.1016/j.micpro.2020.103534)",
    ]
    normalised = {normalise_doi(form) for form in surface_forms}
    assert normalised == {"10.1016/j.micpro.2020.103534"}, (
        f"expected one canonical value, got {normalised}"
    )


class TestNonDoiIdentifiers:
    def test_extracts_arxiv_variants_and_converts_to_doi(self):
        from app.matching.doi import arxiv_to_doi, extract_arxiv_ids, first_arxiv

        assert first_arxiv("Wang et al., 2024, arXiv:2407.13278") == "2407.13278"
        assert first_arxiv("https://arxiv.org/abs/2407.13278v2") == "2407.13278v2"
        assert first_arxiv("https://arxiv.org/pdf/2407.13278.pdf") == "2407.13278"
        assert first_arxiv("arXiv:hep-th/9901001") == "hep-th/9901001"
        assert arxiv_to_doi("2407.13278v2") == "10.48550/arxiv.2407.13278"
        assert extract_arxiv_ids("See arXiv:2407.13278 and https://arxiv.org/abs/2407.13278") == [
            "2407.13278"
        ]

    def test_extracts_pmid_pmcid_and_combined_identifiers(self):
        from app.matching.doi import extract_identifiers, first_pmcid, first_pmid

        text = "Smith J. Sample study. 2021. PMID: 34567890; PMCID: PMC8456789."
        assert first_pmid(text) == "34567890"
        assert first_pmcid(text) == "PMC8456789"
        ids = extract_identifiers(text)
        assert ids == {
            "doi": None,
            "arxiv": None,
            "pmid": "34567890",
            "pmcid": "PMC8456789",
        }
