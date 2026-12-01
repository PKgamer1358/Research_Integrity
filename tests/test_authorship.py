"""Tests for authorship ingest and the author_overlap term's data.

WHY THIS MODULE EXISTS. `author` and `authorship` sat empty from migration 001
until migration 007 — 0 rows against 74,787 papers — because the ingester
never read the CSV's Author column. That was not a cosmetic gap. The
confidence formula weights author overlap at 0.25, so with no authorship rows
every non-DOI reference capped at

    0.55 x 1.0 (title) + 0.25 x 0.0 (authors) + 0.20 x 1.0 (year) = 0.750

against a 0.820 threshold, and the fuzzy branch of the matching cascade was
unreachable: a reference to a paper in our own corpus, with a perfect title
and an exact year, was reported "could not verify" for want of data already
sitting on disk.

These tests pin the three things that have to stay true for that not to
regress: the names are parsed correctly, they are stored correctly, and a
DOI-less reference to a known paper actually matches.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from app.matching.matcher import (  # noqa: E402
    MATCH_CONFIDENCE_THRESHOLD,
    canonical_author_name,
    fold_punctuation,
    normalise_name,
)


# ---------------------------------------------------------------------------
# Name canonicalisation
# ---------------------------------------------------------------------------

class TestFoldPunctuation:
    """Unicode punctuation measured in the real Author column.

    NFKD does not cover this: it maps U+00A0 to a space and U+2011 to U+2010,
    but leaves U+2010 and U+2019 alone. Unfolded, "St‐Hilaire" and
    "St-Hilaire" are two different authors who never match each other.
    """

    @pytest.mark.parametrize("raw,expected", [
        ("St‐Hilaire", "St-Hilaire"),      # U+2010 hyphen
        ("St‑Hilaire", "St-Hilaire"),      # U+2011 non-breaking hyphen
        ("Shu‐tong", "Shu-tong"),
        ("O’Brien", "O'Brien"),            # U+2019 right single quote
        ("O‘Brien", "O'Brien"),
        ("Jean Dupont", "Jean Dupont"),    # U+00A0 no-break space
        ("A–B", "A-B"),                    # en dash
        ("A—B", "A-B"),                    # em dash
    ])
    def test_folds_to_ascii(self, raw, expected):
        assert fold_punctuation(raw) == expected

    def test_leaves_ascii_alone(self):
        assert fold_punctuation("St-Hilaire O'Brien") == "St-Hilaire O'Brien"

    def test_empty_and_none(self):
        assert fold_punctuation("") == ""
        assert fold_punctuation(None) == ""

    def test_a_folded_and_unfolded_name_normalise_equal(self):
        """The property that actually matters: the two spellings have to meet
        at the same key, or the overlap term silently misses."""
        assert normalise_name("St‐Hilaire") == normalise_name("St-Hilaire")
        assert normalise_name("O’Brien") == normalise_name("O'Brien")


class TestCanonicalAuthorName:
    def test_folds_punctuation_and_collapses_whitespace(self):
        assert canonical_author_name("  Walter   Amedzro St‐Hilaire  ") == \
            "Walter Amedzro St-Hilaire"

    def test_preserves_accents(self):
        """This is a DISPLAY name — "Muñoz" should read as written. Uniqueness
        still treats it as equal to "Munoz" because the column collates
        utf8mb4_0900_ai_ci, so folding here would lose the diacritic for
        nothing."""
        assert canonical_author_name("Ricardo Muñoz") == "Ricardo Muñoz"

    def test_empty(self):
        assert canonical_author_name("") == ""
        assert canonical_author_name("   ") == ""


# ---------------------------------------------------------------------------
# Parsing the Author cell
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def parse_authors():
    ingest = pytest.importorskip("ingest_retraction_watch")
    return ingest.parse_authors


class TestParseAuthors:
    def test_splits_on_semicolons(self, parse_authors):
        assert parse_authors("Zhongbo Wang;Qi Wu") == ["Zhongbo Wang", "Qi Wu"]

    def test_preserves_listed_order(self, parse_authors):
        """author_order is stored, and first authorship is the position that
        carries meaning — so order is data, not presentation."""
        assert parse_authors("C Third;A First;B Second") == [
            "C Third", "A First", "B Second"]

    def test_strips_surrounding_whitespace(self, parse_authors):
        assert parse_authors(" A One ; B Two ") == ["A One", "B Two"]

    def test_folds_unicode_punctuation(self, parse_authors):
        assert parse_authors("Walter Amedzro St‐Hilaire") == [
            "Walter Amedzro St-Hilaire"]

    def test_drops_duplicates_within_a_row_keeping_the_first_position(
        self, parse_authors
    ):
        """authorship's primary key is (paper_id, author_id), so a repeated
        name in one cell would otherwise collide."""
        assert parse_authors("A One;B Two;A One") == ["A One", "B Two"]

    def test_deduplicates_case_insensitively(self, parse_authors):
        assert parse_authors("A One;a one") == ["A One"]

    def test_ignores_empty_segments(self, parse_authors):
        assert parse_authors("A One;;B Two;") == ["A One", "B Two"]

    def test_rejects_a_name_longer_than_the_column(self, parse_authors):
        """display_name is VARCHAR(255) and the longest real name is 108
        characters, so anything longer is a malformed cell. Truncating it
        would mint a bogus author rather than skip a bad row."""
        assert parse_authors("x" * 256) == []
        assert parse_authors("x" * 255) == ["x" * 255]

    def test_blank_cell(self, parse_authors):
        assert parse_authors("") == []
        assert parse_authors(None) == []


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

class TestUpsertAuthors:
    def test_inserts_and_returns_ids(self, db):
        from app.repositories import retraction_repo as repo

        names = ["RIC Test Alpha", "RIC Test Beta"]
        mapping = repo.upsert_authors(db, names)
        assert set(mapping) == set(names)
        assert all(isinstance(v, int) for v in mapping.values())

    def test_is_idempotent(self, db):
        """Migration 007's unique key is what makes this true, and the
        authorship backfill relies on being safe to re-run."""
        from app.repositories import retraction_repo as repo

        first = repo.upsert_authors(db, ["RIC Test Gamma"])
        second = repo.upsert_authors(db, ["RIC Test Gamma"])
        assert first == second

    def test_deduplicates_the_input(self, db):
        from app.repositories import retraction_repo as repo

        mapping = repo.upsert_authors(db, ["RIC Test Delta", "RIC Test Delta"])
        assert len(mapping) == 1

    def test_an_accented_name_collides_with_its_folded_form(self, db):
        """utf8mb4_0900_ai_ci is accent-insensitive, so these are ONE author.
        Documented in migration 007 as intended, and asserted here because it
        is surprising enough to be mistaken for a bug later."""
        from app.repositories import retraction_repo as repo

        mapping = repo.upsert_authors(db, ["RIC Test Muñoz", "RIC Test Munoz"])
        assert len(set(mapping.values())) == 1

    def test_empty_input(self, db):
        from app.repositories import retraction_repo as repo

        assert repo.upsert_authors(db, []) == {}
        assert repo.upsert_authors(db, ["", "   "]) == {}


class TestLinkAuthorships:
    def test_links_a_paper_to_its_authors_in_order(self, db):
        from app.repositories import retraction_repo as repo
        from tests.conftest import make_paper

        registry = {"paper": [], "app_user": [], "submission": [], "venue": []}
        paper_id = make_paper(db, registry, title="RIC authorship test paper")
        ids = repo.upsert_authors(db, ["RIC Link One", "RIC Link Two"])
        triples = [(paper_id, ids["RIC Link One"], 1),
                   (paper_id, ids["RIC Link Two"], 2)]
        assert repo.link_authorships(db, triples) == 2

        # Read back through the same function the matcher uses, so this covers
        # the join and the ORDER BY as well as the write.
        from app.repositories import paper_repo

        got = paper_repo.authors_for_papers(db, [paper_id])
        assert got[paper_id] == ["RIC Link One", "RIC Link Two"]

    def test_a_repeated_pair_does_not_abort_the_chunk(self, db):
        """INSERT IGNORE, because the primary key is (paper_id, author_id) and
        a plain INSERT would fail the whole executemany on one duplicate."""
        from app.repositories import retraction_repo as repo
        from tests.conftest import make_paper

        registry = {"paper": [], "app_user": [], "submission": [], "venue": []}
        paper_id = make_paper(db, registry, title="RIC duplicate pair paper")
        ids = repo.upsert_authors(db, ["RIC Dup One"])
        author_id = ids["RIC Dup One"]
        repo.link_authorships(db, [(paper_id, author_id, 1)])
        # Second pass with the same pair plus a different order value.
        repo.link_authorships(db, [(paper_id, author_id, 5)])

        with db.cursor() as cur:
            cur.execute(
                "SELECT author_order FROM authorship "
                "WHERE paper_id = %s AND author_id = %s",
                (paper_id, author_id),
            )
            rows = cur.fetchall()
        assert len(rows) == 1
        assert rows[0][0] == 1, "IGNORE must keep the first position"

    def test_empty_input(self, db):
        from app.repositories import retraction_repo as repo

        assert repo.link_authorships(db, []) == 0

    def test_author_order_must_be_positive(self, db):
        """chk_author_order_positive. Order is 1-based because "author 0" has
        no meaning in a citation."""
        import pymysql

        from app.repositories import retraction_repo as repo
        from tests.conftest import make_paper

        registry = {"paper": [], "app_user": [], "submission": [], "venue": []}
        paper_id = make_paper(db, registry, title="RIC bad order paper")
        ids = repo.upsert_authors(db, ["RIC Order Zero"])
        with pytest.raises(pymysql.err.MySQLError):
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO authorship (paper_id, author_id, author_order) "
                    "VALUES (%s, %s, 0)",
                    (paper_id, ids["RIC Order Zero"]),
                )


# ---------------------------------------------------------------------------
# The corpus, and the coverage this buys
# ---------------------------------------------------------------------------

class TestCorpusAuthorship:
    """Data-level assertions against the ingested corpus.

    These are about the DATA, not the code, so they skip rather than fail when
    the backfill has not been run — a fresh clone has an empty database.
    """

    def test_authorship_is_populated(self, db):
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM authorship")
            links = cur.fetchone()[0]
        if links == 0:
            pytest.skip(
                "authorship empty — run "
                "`python scripts/ingest_retraction_watch.py --backfill-authors`"
            )
        assert links > 250_000, (
            f"only {links:,} authorship links; the corpus should carry roughly "
            "287,000. A partial backfill silently lowers match confidence."
        )

    def test_most_papers_have_at_least_one_author(self, db):
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM authorship")
            if cur.fetchone()[0] == 0:
                pytest.skip("authorship empty — run the backfill")
            cur.execute("SELECT COUNT(DISTINCT paper_id) FROM authorship")
            covered = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM paper")
            total = cur.fetchone()[0]
        assert covered / total > 0.85, (
            f"only {covered:,}/{total:,} papers have authors"
        )

    def test_no_stored_name_holds_unfolded_unicode_punctuation(self, db):
        """Checked with a BINARY comparison. The column collates
        utf8mb4_0900_ai_ci, under which LIKE '%<U+2010>%' also matches an
        ASCII hyphen — so the obvious query reports almost every row and
        proves nothing."""
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM author")
            if cur.fetchone()[0] == 0:
                pytest.skip("author empty — run the backfill")
            for char in ("‐", "‑", "’", " "):
                cur.execute(
                    "SELECT COUNT(*) FROM author WHERE INSTR("
                    "CONVERT(display_name USING binary), "
                    "CONVERT(%s USING binary)) > 0",
                    (char,),
                )
                count = cur.fetchone()[0]
                assert count == 0, (
                    f"{count:,} names still hold U+{ord(char):04X}; these never "
                    "match their ASCII spelling"
                )

    def test_a_doi_less_reference_to_a_real_paper_now_matches(self, db):
        """The regression guard for the whole fix.

        Builds a Vancouver-style reference from a real paper's own title, year
        and authors, with no DOI, and requires it to clear the threshold. This
        is the case that returned exactly 0.750 and UNVERIFIABLE before
        authorship existed.
        """
        from app.matching.matcher import ReferenceMatcher

        with db.cursor() as cur:
            cur.execute("""
                SELECT p.title, p.pub_year,
                       GROUP_CONCAT(a.display_name
                                    ORDER BY ap.author_order SEPARATOR '|')
                  FROM paper p
                  JOIN authorship ap ON ap.paper_id = p.paper_id
                  JOIN author a      ON a.author_id = ap.author_id
                 WHERE p.title IS NOT NULL
                   AND CHAR_LENGTH(p.title) BETWEEN 40 AND 110
                   AND p.pub_year IS NOT NULL
                 GROUP BY p.paper_id
                HAVING COUNT(*) BETWEEN 2 AND 5
                 LIMIT 1
            """)
            row = cur.fetchone()
        if row is None:
            pytest.skip("no authored paper in the corpus — run the backfill")

        title, year, names = row[0], row[1], row[2].split("|")
        vancouver = ", ".join(
            f"{n.split()[-1]} {''.join(p[0] for p in n.split()[:-1])}"
            for n in names
        )
        reference = f"{vancouver}. {title}. Journal of Research. {year}."

        result = ReferenceMatcher(db).match(reference)
        assert result.confidence is not None
        assert result.confidence >= MATCH_CONFIDENCE_THRESHOLD, (
            f"a DOI-less reference built from the paper's own title, year and "
            f"authors scored {result.confidence} with parts "
            f"{result.score_parts} — the fuzzy path is unreachable again"
        )
