"""Tests for venue ingest and the DOAJ legitimacy signal (docs/03 §1.4).

THE CENTRAL PROPERTY these tests protect is that absence is not evidence.
A venue check produces something a user reads as a judgement on where they
published, so the three ways of "not being on a list" have to stay distinct:

    LISTED      the list was consulted and holds it
    NOT_LISTED  the list was consulted and does not hold it
    UNKNOWN     the list has no opinion — unreachable, or it does not index
                this kind of venue at all

DOAJ indexes open-access journals. It does not index conference proceedings,
and 8.1% of the venues in this corpus are conferences, so the venue-kind
detection is load-bearing: every conference misclassified as a journal is one
unfounded flag on somebody's reference.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from app.clients.doaj import (  # noqa: E402
    ANSWERABLE_KINDS,
    STATUS_LISTED,
    STATUS_NOT_LISTED,
    STATUS_UNKNOWN,
    DoajAnswer,
    DoajClient,
    titles_match,
)
from app.matching.matcher import canonical_venue_name  # noqa: E402


@pytest.fixture(scope="module")
def ingest():
    return pytest.importorskip("ingest_retraction_watch")


# ---------------------------------------------------------------------------
# Name parsing
# ---------------------------------------------------------------------------

class TestVenueNameParsing:
    def test_whitespace_and_tabs_are_collapsed(self, ingest):
        """The Journal column carries tabs and no-break spaces; unfolded they
        would create a second venue row for the same journal."""
        assert ingest.parse_venue_name("  PLoS\t One  ") == "PLoS One"

    def test_unicode_punctuation_is_folded(self, ingest):
        assert ingest.parse_venue_name("Acta Neuro‐Chirurgica") == \
            "Acta Neuro-Chirurgica"
        assert ingest.parse_venue_name("Jean Journal") == "Jean Journal"

    def test_accents_are_preserved(self):
        """A display name should read as written; the column collates
        accent-insensitively, so uniqueness still merges the variants."""
        assert canonical_venue_name("Revista Española") == "Revista Española"

    def test_a_semicolon_is_not_a_separator(self, ingest):
        """Unlike Author and Reason, this column is NOT multi-valued — only 2
        of 8,761 names contain a semicolon, so splitting would turn two
        legitimate names into four fragments."""
        name = "Forum: Trends in Experimental and Clinical Medicine; Series B"
        assert ingest.parse_venue_name(name) == name

    def test_a_name_longer_than_the_column_is_rejected_not_truncated(self, ingest):
        """Truncating would mint a venue that does not exist and then attach
        papers to it. The longest real name is 455 characters."""
        assert ingest.parse_venue_name("x" * 513) is None
        assert ingest.parse_venue_name("x" * 512) == "x" * 512

    def test_blank_becomes_none(self, ingest):
        for value in ("", "   ", None, "\t\n"):
            assert ingest.parse_venue_name(value) is None


# ---------------------------------------------------------------------------
# Venue kind — the rule that decides whether DOAJ is asked at all
# ---------------------------------------------------------------------------

class TestVenueKind:
    @pytest.mark.parametrize("name", [
        "2011 International Conference on E-Business and E-Government (ICEE)",
        "10th IEEE International Conference on Electronics",
        "Proceedings of the National Academy of Sciences Workshop",
        "International Symposium on Circuits",
        "World Congress on Engineering",
    ])
    def test_obvious_conferences(self, ingest, name):
        assert ingest.detect_venue_kind(name) == "conference"

    def test_a_missing_space_does_not_hide_a_conference(self, ingest):
        """Real data: "2010 2nd IEEE InternationalConference on Network
        Infrastructure". \\bconference\\b does not match it, which is why the
        pattern has no left word boundary."""
        assert ingest.detect_venue_kind(
            "2010 2nd IEEE InternationalConference on Network Infrastructure"
        ) == "conference"

    @pytest.mark.parametrize("name", [
        "2010 Intl Conf Innovative Computing & Comm",
        "2011 2nd Intl Conf on Artificial Intelligence",
    ])
    def test_abbreviated_conferences(self, ingest, name):
        assert ingest.detect_venue_kind(name) == "conference"

    @pytest.mark.parametrize("name", [
        "AFRICON 2015", "AEECS 2021", "Interspeech 2025",
        "AHFE 2021: Advances in Human Factors", "IEEE EUROCON 2009",
        "AIAA Scitech 2019 Forum",
    ])
    def test_a_year_anywhere_marks_a_conference(self, ingest, name):
        """None of these carry a conference keyword. A four-digit year is the
        strongest signal available and the reason the word patterns can stay
        narrow — measured at 62 conferences out of the 64 names no other rule
        catches."""
        assert ingest.detect_venue_kind(name) == "conference"

    @pytest.mark.parametrize("name", [
        "Forum Mathematicum", "Semigroup Forum", "Computer Graphics Forum",
        "Sociological Forum", "JAMA Health Forum", "Materials Science Forum",
        "Open Forum Infectious Diseases", "Anthropological Forum",
    ])
    def test_forum_alone_does_not_mark_a_conference(self, ingest, name):
        """THE REASON THERE IS NO "forum" RULE. \\bforum\\b matches 33 names
        of which only about three are conferences; these are all real
        journals, and classing them as conferences would make DOAJ decline to
        answer about 28 venues it could have answered for."""
        assert ingest.detect_venue_kind(name) == "journal"

    @pytest.mark.parametrize("name,kind", [
        ("BioRxiv", "repository"), ("arXiv", "repository"),
        ("Research Square", "repository"), ("OSF Preprints", "repository"),
        ("Handbook of Statistics", "book"),
        ("Encyclopedia of Materials", "book"),
        ("PLoS One", "journal"), ("3 Biotech", "journal"),
        ("ACS Omega", "journal"),
        ("Journal of Intelligent & Fuzzy Systems", "journal"),
    ])
    def test_other_kinds(self, ingest, name, kind):
        assert ingest.detect_venue_kind(name) == kind

    def test_repository_is_checked_before_conference(self, ingest):
        """A preprint server name can contain "Proceedings"."""
        assert ingest.detect_venue_kind(
            "arXiv Proceedings Archive") == "repository"

    def test_a_known_false_positive_is_accepted_deliberately(self, ingest):
        """`Periodontology 2000` is a real Wiley journal whose title contains
        a year, so the year rule misclassifies it.

        Kept because THE TWO ERRORS ARE NOT SYMMETRIC: a conference mistaken
        for a journal produces a venue flag the data does not support, while a
        journal mistaken for a conference only means DOAJ is not asked — no
        flag, no claim, just a gap. 62 false flags avoided at the cost of 2
        venues we decline to have an opinion about.
        """
        assert ingest.detect_venue_kind("Periodontology 2000") == "conference"

    def test_blank_is_unknown_not_journal(self, ingest):
        """Guessing "journal" for a missing name would send a nameless venue
        to DOAJ and record whatever came back."""
        assert ingest.detect_venue_kind("") == "unknown"
        assert ingest.detect_venue_kind(None) == "unknown"


# ---------------------------------------------------------------------------
# DOAJ title matching
# ---------------------------------------------------------------------------

class TestTitlesMatch:
    def test_case_differences_still_match(self):
        """Measured against the live API: querying "PLoS One" returns a
        journal titled "PLoS ONE". An exact string test would report a real
        open-access journal as absent."""
        assert titles_match("PLoS One", "PLoS ONE")

    def test_punctuation_and_accents_are_folded(self):
        assert titles_match("Journal of Cancer & Therapy",
                            "Journal of Cancer and Therapy") is False
        assert titles_match("Revista Española", "Revista Espanola")
        assert titles_match("BMJ Open: Research", "BMJ Open Research")

    def test_a_longer_title_does_not_match(self):
        """THE case that makes result-counting useless. Querying "The Lancet"
        returns 12 journals — Lancet Regional Health, Lancet Primary Care and
        so on — and none of them is The Lancet, which is subscription-only.
        Treating total > 0 as LISTED would mark it open-access."""
        assert not titles_match("The Lancet",
                                "The Lancet Regional Health. Western Pacific")
        assert not titles_match("The Lancet", "The Lancet Primary Care")

    def test_a_near_miss_does_not_match(self):
        """Equality on the normalised form rather than a similarity score.
        These are different journals with different standards, and the output
        is shown to a user as a flag against their reference."""
        assert not titles_match("Journal of Cancer Research",
                                "Journal of Cancer Research and Therapeutics")

    def test_empty_never_matches(self):
        assert not titles_match("", "")
        assert not titles_match("", "Anything")
        assert not titles_match("Anything", "")


# ---------------------------------------------------------------------------
# DOAJ client interpretation
# ---------------------------------------------------------------------------

class _FakeHttp:
    def __init__(self, payload=None, error=None):
        self._payload = payload or {}
        self._error = error
        self.calls = 0

    def get(self, path, params=None):
        self.calls += 1
        if self._error:
            raise self._error
        return self._payload


def _client(payload=None, error=None):
    client = DoajClient()
    client._http = _FakeHttp(payload, error)
    return client


def _journal(title, alternate=None, jid=None):
    bibjson = {"title": title}
    if alternate:
        bibjson["alternate_title"] = alternate
    entry = {"bibjson": bibjson}
    if jid:
        entry["id"] = jid
    return entry


class TestDoajClient:
    def test_an_equivalent_title_is_listed(self):
        client = _client({"total": 1, "results": [_journal("PLoS ONE", jid="abc")]})
        answer = client.lookup_journal("PLoS One")
        assert answer.status == STATUS_LISTED
        assert answer.matched_title == "PLoS ONE"
        assert answer.source_url == "https://doaj.org/toc/abc"

    def test_results_without_an_equivalent_title_are_not_listed(self):
        client = _client({"total": 12, "results": [
            _journal("The Lancet Regional Health. Western Pacific"),
            _journal("The Lancet Primary Care"),
        ]})
        answer = client.lookup_journal("The Lancet")
        assert answer.status == STATUS_NOT_LISTED
        assert answer.total_results == 12
        assert "none of them this one" in answer.explanation

    def test_no_results_is_not_listed(self):
        answer = _client({"total": 0, "results": []}).lookup_journal("Nothing")
        assert answer.status == STATUS_NOT_LISTED
        assert answer.explanation == "Not in DOAJ."

    def test_an_alternate_title_counts_as_a_match(self):
        client = _client({"total": 1, "results": [
            _journal("Zeitschrift für Chemie", alternate="Journal of Chemistry")
        ]})
        assert client.lookup_journal("Journal of Chemistry").status == STATUS_LISTED

    @pytest.mark.parametrize("kind", ["conference", "book", "repository"])
    def test_an_unindexed_kind_is_unknown_without_a_request(self, kind):
        """DOAJ has no opinion on these, so asking and recording the
        inevitable "absent" would manufacture a flag. No HTTP call is made."""
        client = _client({"total": 0, "results": []})
        answer = client.lookup_journal("Some Venue", venue_kind=kind)
        assert answer.status == STATUS_UNKNOWN
        assert client._http.calls == 0
        assert answer.not_indexed
        assert answer.error is None

    def test_not_indexed_reads_differently_from_a_failure(self):
        """"We chose not to ask" and "we asked and it broke" are different
        facts; reporting the first as the second overstates how degraded the
        answer is. Both yield UNKNOWN, but only one means something is wrong."""
        from app.clients.base import UpstreamUnavailable

        skipped = _client().lookup_journal("X", venue_kind="conference")
        broken = _client(error=UpstreamUnavailable("502")).lookup_journal("X")

        assert skipped.status == broken.status == STATUS_UNKNOWN
        assert "Not applicable" in skipped.explanation
        assert "could not be consulted" in broken.explanation
        assert skipped.answered is False and broken.answered is False

    def test_an_upstream_failure_is_unknown_not_not_listed(self):
        """A timeout did not teach us the venue is missing. Recording
        NOT_LISTED would flag a venue on the strength of our own outage."""
        from app.clients.base import UpstreamUnavailable

        answer = _client(error=UpstreamUnavailable("503")).lookup_journal("X")
        assert answer.status == STATUS_UNKNOWN
        assert answer.error

    def test_a_404_is_unknown_not_not_listed(self):
        """DOAJ returns results rather than 404 for an unmatched search, so a
        404 means the endpoint moved. Reporting NOT_LISTED would flag every
        venue in the corpus the day DOAJ changes its URL scheme."""
        from app.clients.base import UpstreamNotFound

        answer = _client(error=UpstreamNotFound("gone")).lookup_journal("X")
        assert answer.status == STATUS_UNKNOWN

    def test_a_blank_name_is_not_sent_upstream(self):
        client = _client()
        assert client.lookup_journal("  ").status == STATUS_UNKNOWN
        assert client._http.calls == 0

    def test_a_quote_in_a_name_cannot_break_the_query(self):
        r"""DOAJ's search is Elasticsearch-backed, so an unescaped double
        quote would close the phrase early and the rest would parse as query
        syntax."""
        assert DoajClient._escape('A "Quoted" Journal') == \
            'A \\"Quoted\\" Journal'
        assert DoajClient._escape("back\\slash") == "back\\\\slash"

    def test_unknown_is_not_treated_as_an_answer(self):
        assert DoajAnswer(status=STATUS_UNKNOWN, queried_name="x").answered is False
        assert DoajAnswer(status=STATUS_LISTED, queried_name="x").answered is True

    def test_journal_and_unknown_are_the_answerable_kinds(self):
        """A venue whose kind could not be determined is still worth asking
        about — the name might be a journal, and UNKNOWN costs nothing to
        record if it is not."""
        assert ANSWERABLE_KINDS == {"journal", "unknown"}


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

class TestVenueStorage:
    def test_upsert_returns_ids_and_deduplicates(self, db):
        from app.repositories import retraction_repo as repo

        mapping = repo.upsert_venues(db, [
            ("RIC Test Journal Alpha", "RIC Press", "journal"),
            ("RIC Test Journal Alpha", "RIC Press", "journal"),
            ("RIC Test Conf Beta", None, "conference"),
        ])
        assert set(mapping) == {"RIC Test Journal Alpha", "RIC Test Conf Beta"}

    def test_upsert_is_idempotent(self, db):
        """Migration 010's unique key is what makes this true, and the
        backfill relies on being safe to re-run."""
        from app.repositories import retraction_repo as repo

        first = repo.upsert_venues(db, [("RIC Test Gamma", "P", "journal")])
        second = repo.upsert_venues(db, [("RIC Test Gamma", "P", "journal")])
        assert first == second

    def test_a_blank_publisher_does_not_erase_a_known_one(self, db):
        """COALESCE on publisher: a later row with an empty cell must not
        clear a value an earlier row supplied."""
        from app.repositories import retraction_repo as repo

        repo.upsert_venues(db, [("RIC Test Delta", "Real Publisher", "journal")])
        repo.upsert_venues(db, [("RIC Test Delta", None, "journal")])
        with db.cursor() as cur:
            cur.execute("SELECT publisher FROM venue WHERE name = %s",
                        ("RIC Test Delta",))
            assert cur.fetchone()[0] == "Real Publisher"

    def test_names_differing_only_by_case_are_one_venue(self, db):
        """utf8mb4_0900_ai_ci, and measured: the corpus holds 5 such pairs
        ("NeuroToxicology" / "Neurotoxicology"), all the same journal."""
        from app.repositories import retraction_repo as repo

        mapping = repo.upsert_venues(db, [
            ("RIC Test Epsilon", None, "journal"),
            ("ric test epsilon", None, "journal"),
        ])
        assert len(set(mapping.values())) == 1

    def test_linking_only_fills_an_empty_venue_id(self, db):
        """So a venue corrected by a better source is not overwritten by the
        CSV on every re-run."""
        from app.repositories import retraction_repo as repo
        from tests.conftest import make_paper

        registry = {"paper": [], "app_user": [], "submission": [], "venue": []}
        paper_id = make_paper(db, registry, title="RIC venue link test")
        ids = repo.upsert_venues(db, [("RIC Test Zeta", None, "journal")])
        first = ids["RIC Test Zeta"]
        other = repo.upsert_venues(db, [("RIC Test Eta", None, "journal")])["RIC Test Eta"]

        assert repo.link_papers_to_venues(db, [(first, paper_id)]) == 1
        repo.link_papers_to_venues(db, [(other, paper_id)])

        with db.cursor() as cur:
            cur.execute("SELECT venue_id FROM paper WHERE paper_id = %s",
                        (paper_id,))
            assert cur.fetchone()[0] == first

    def test_empty_input(self, db):
        from app.repositories import retraction_repo as repo

        assert repo.upsert_venues(db, []) == {}
        assert repo.link_papers_to_venues(db, []) == 0


class TestSetVenueListing:
    @pytest.mark.parametrize("status", ["LISTED", "NOT_LISTED", "DELISTED",
                                        "UNKNOWN"])
    def test_every_valid_status_is_accepted(self, db, status):
        from app.repositories import retraction_repo as repo

        venue_id = repo.upsert_venues(
            db, [("RIC Test Listing Venue", None, "journal")]
        )["RIC Test Listing Venue"]
        repo.set_venue_listing(db, venue_id=venue_id, list_name="DOAJ",
                               status=status)
        with db.cursor() as cur:
            cur.execute("SELECT status FROM venue_listing "
                        " WHERE venue_id = %s AND list_name = 'DOAJ'",
                        (venue_id,))
            assert cur.fetchone()[0] == status

    def test_a_lower_case_status_is_normalised_not_refused(self, db):
        """MySQL's utf8mb4_0900_ai_ci makes both the procedure's NOT IN guard
        and the ENUM case-insensitive, so 'listed' passes validation and is
        stored as 'LISTED'. Worth pinning rather than assuming: a caller
        reading the stored value gets the canonical form, so nothing
        downstream has to case-fold it.
        """
        from app.repositories import retraction_repo as repo

        venue_id = repo.upsert_venues(
            db, [("RIC Test Lower Status", None, "journal")]
        )["RIC Test Lower Status"]
        repo.set_venue_listing(db, venue_id=venue_id, list_name="DOAJ",
                               status="listed")
        with db.cursor() as cur:
            cur.execute("SELECT status FROM venue_listing "
                        " WHERE venue_id = %s AND list_name = 'DOAJ'",
                        (venue_id,))
            assert cur.fetchone()[0] == "LISTED"

    @pytest.mark.parametrize("bad", ["MAYBE", "", "DROP TABLE", "NOT LISTED"])
    def test_an_invalid_status_is_refused(self, db, bad):
        """The procedure validates, so a typo becomes an error rather than a
        silently wrong row in a table the report draws accusations from."""
        import pymysql

        from app.repositories import retraction_repo as repo

        venue_id = repo.upsert_venues(
            db, [("RIC Test Bad Status", None, "journal")]
        )["RIC Test Bad Status"]
        with pytest.raises(pymysql.err.MySQLError):
            repo.set_venue_listing(db, venue_id=venue_id, list_name="DOAJ",
                                   status=bad)

    def test_an_invalid_list_name_is_refused(self, db):
        import pymysql

        from app.repositories import retraction_repo as repo

        venue_id = repo.upsert_venues(
            db, [("RIC Test Bad List", None, "journal")]
        )["RIC Test Bad List"]
        with pytest.raises(pymysql.err.MySQLError):
            repo.set_venue_listing(db, venue_id=venue_id,
                                   list_name="NOT_A_LIST", status="LISTED")

    def test_re_checking_updates_rather_than_duplicating(self, db):
        """uq_venue_listing (venue_id, list_name). DOAJ delists journals, so a
        status is a fact with a shelf life and must be replaceable."""
        from app.repositories import retraction_repo as repo

        venue_id = repo.upsert_venues(
            db, [("RIC Test Recheck", None, "journal")]
        )["RIC Test Recheck"]
        repo.set_venue_listing(db, venue_id=venue_id, list_name="DOAJ",
                               status="LISTED")
        repo.set_venue_listing(db, venue_id=venue_id, list_name="DOAJ",
                               status="DELISTED")
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*), MAX(status) FROM venue_listing "
                        " WHERE venue_id = %s AND list_name = 'DOAJ'",
                        (venue_id,))
            count, status = cur.fetchone()
        assert count == 1
        assert status == "DELISTED"


class TestStaleSelection:
    def test_only_the_requested_kinds_are_returned(self, db):
        """A list only covers some kinds of venue, and asking DOAJ about a
        conference is worse than meaningless."""
        from app.repositories import retraction_repo as repo

        rows = repo.venues_needing_listing(db, "DOAJ", kinds=("journal",),
                                           limit=200)
        assert all(r["venue_kind"] == "journal" for r in rows)

    def test_an_unchecked_venue_is_returned(self, db):
        from app.repositories import retraction_repo as repo

        repo.upsert_venues(db, [("RIC Test Unchecked Venue", None, "journal")])
        rows = repo.venues_needing_listing(db, "DOAJ", kinds=("journal",),
                                           limit=100_000)
        assert any(r["name"] == "RIC Test Unchecked Venue" for r in rows)

    def test_a_freshly_checked_venue_is_not_returned(self, db):
        from app.repositories import retraction_repo as repo

        venue_id = repo.upsert_venues(
            db, [("RIC Test Fresh Venue", None, "journal")]
        )["RIC Test Fresh Venue"]
        repo.set_venue_listing(db, venue_id=venue_id, list_name="DOAJ",
                               status="LISTED")
        rows = repo.venues_needing_listing(db, "DOAJ", kinds=("journal",),
                                           limit=100_000)
        assert all(r["venue_id"] != venue_id for r in rows)


# ---------------------------------------------------------------------------
# The corpus, and the graded view
# ---------------------------------------------------------------------------

class TestCorpusVenues:
    """Data-level assertions. These skip rather than fail when the backfill
    has not been run, because a fresh clone has an empty database."""

    def _skip_unless_loaded(self, db) -> int:
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM venue")
            count = cur.fetchone()[0]
        if count < 1000:
            pytest.skip(
                "venues not loaded — run "
                "`python scripts/ingest_retraction_watch.py --backfill-venues`"
            )
        return count

    def test_venues_are_populated(self, db):
        count = self._skip_unless_loaded(db)
        assert count > 8000, (
            f"only {count:,} venues; the corpus carries 8,754 distinct "
            "journal names"
        )

    def test_most_papers_are_linked_to_a_venue(self, db):
        self._skip_unless_loaded(db)
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM paper WHERE venue_id IS NOT NULL")
            linked = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM paper")
            total = cur.fetchone()[0]
        assert linked / total > 0.85, f"only {linked:,}/{total:,} linked"

    def test_the_graded_view_has_real_data_behind_it(self, db):
        """v_venue_risk is graded (docs/10 §2.5) and was running over a single
        hand-seeded row. A view is only as defensible as its data."""
        self._skip_unless_loaded(db)
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM v_venue_risk")
            assert cur.fetchone()[0] > 8000

    def test_no_stored_name_holds_unfolded_unicode_punctuation(self, db):
        """Checked with a BINARY comparison: the column collates
        accent-insensitively, so LIKE '%<U+2010>%' also matches an ASCII
        hyphen and would report almost every row."""
        self._skip_unless_loaded(db)
        with db.cursor() as cur:
            for char in ("‐", "‑", "’", " ", "\t"):
                cur.execute(
                    "SELECT COUNT(*) FROM venue WHERE INSTR("
                    "CONVERT(name USING binary), "
                    "CONVERT(%s USING binary)) > 0", (char,))
                count = cur.fetchone()[0]
                assert count == 0, (
                    f"{count:,} venue names hold U+{ord(char):04X}"
                )

    def test_conferences_are_a_plausible_share_of_the_corpus(self, db):
        """Measured at 8.1%. A sudden move either way means the kind patterns
        changed behaviour, which changes how many venues DOAJ is asked about —
        and every conference wrongly classed a journal is one unfounded flag.
        """
        self._skip_unless_loaded(db)
        with db.cursor() as cur:
            cur.execute("SELECT venue_kind, COUNT(*) FROM venue "
                        " GROUP BY venue_kind")
            counts = dict(cur.fetchall())
        total = sum(counts.values())
        share = counts.get("conference", 0) / total
        assert 0.05 < share < 0.12, f"conferences are {share:.1%} of venues"

    def test_no_conference_was_ever_asked_about_doaj(self, db):
        """THE PROPERTY THAT MATTERS. DOAJ does not index conferences, so a
        LISTED or NOT_LISTED status on one would be a recorded opinion that
        DOAJ never held — and NOT_LISTED is what produces a flag."""
        self._skip_unless_loaded(db)
        with db.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*)
                  FROM venue_listing vl
                  JOIN venue v ON v.venue_id = vl.venue_id
                 WHERE vl.list_name = 'DOAJ'
                   AND v.venue_kind IN ('conference', 'book', 'repository')
                   AND vl.status <> 'UNKNOWN'
            """)
            offenders = cur.fetchone()[0]
        assert offenders == 0, (
            f"{offenders} non-journal venues carry a real DOAJ status"
        )
