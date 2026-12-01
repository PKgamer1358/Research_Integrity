-- ============================================================================
-- 010_venue_identity.sql
-- ============================================================================
-- Makes venue.name unique, so venues can be loaded from the Retraction Watch
-- Journal and Publisher columns.
--
-- WHY THIS IS NEEDED. `venue` holds 1 row and `paper.venue_id` is set on 1 of
-- 74,787 papers — both hand-seeded by the demo seeder. The ingester never
-- read the Journal or Publisher columns, which are populated on 100% of
-- 72,831 rows and carry 8,761 distinct journal names and 1,715 publishers.
--
-- The cost of that gap is two-fold:
--
--   1. VENUE_FLAG, one of the seven verdicts in DECISIONS.md A2, has fired
--      exactly once in the project's history — from the demo fixture. It was
--      not a check, it was a prop.
--
--   2. v_venue_risk is a GRADED artefact (docs/10 §2.5) and it was running
--      over a single row. A view is only as defensible as the data behind it.
--
-- This is the same shape as the authorship gap migration 007 fixed: data
-- already on disk, schema already built for it, ingester dropping the column.
--
-- WHAT UNIQUENESS ON A NAME MEANS HERE, and it is a weaker claim than for
-- authors. The Retraction Watch CSV carries no ISSN, so the only available
-- identity is the name string, and journals are cited under many forms —
-- "J. Biol. Chem." and "Journal of Biological Chemistry" are one journal and
-- will become two rows. That is a real limitation and it is recorded rather
-- than hidden:
--
--   * It does not create false venue flags. Two rows for one journal each get
--     looked up in DOAJ on their own name; a lookup that fails to resolve
--     yields status UNKNOWN, not NOT_LISTED (see sp_set_venue_listing below).
--     Fragmentation costs coverage, not correctness.
--   * issn_l is already UNIQUE, so a later ingest carrying an ISSN — OpenAlex
--     publishes them — can merge the fragments without reshaping anything.
--
-- COLLATION. name stays utf8mb4_0900_ai_ci, so uniqueness is case- and
-- accent-insensitive. That is deliberate and measured: the corpus contains 5
-- pairs differing only in case ("NeuroToxicology" / "Neurotoxicology",
-- "The Journal of Urology" / "The journal of Urology"), and these are the
-- same journal in every case.
-- ============================================================================

-- 512 characters of utf8mb4 is 2048 bytes, inside InnoDB's 3072-byte limit, so
-- the key covers the whole column rather than a prefix. The longest name in
-- the current data is 455 characters.
ALTER TABLE venue
    ADD CONSTRAINT uq_venue_name UNIQUE (name);

-- idx_venue_name was a 191-character prefix index on the same column, which
-- the new unique key fully supersedes for equality and prefix lookups.
-- Keeping both would mean maintaining two indexes on one column across 8,761
-- inserts for no gain.
ALTER TABLE venue
    DROP INDEX idx_venue_name;

-- ----------------------------------------------------------------------------
-- sp_set_venue_listing
-- ----------------------------------------------------------------------------
-- Upsert one venue's status on one list.
--
-- THE STATUS VOCABULARY IS THE WHOLE POINT, and conflating two of its values
-- is how a venue check turns into a defamation engine:
--
--   LISTED      the list was consulted and the venue is on it
--   NOT_LISTED  the list was consulted and the venue is NOT on it
--   UNKNOWN     the list could not be consulted, or does not cover this kind
--               of venue at all
--
-- UNKNOWN is not a degraded NOT_LISTED. DOAJ indexes open-access JOURNALS; it
-- does not index conference proceedings, and 628 of the 8,761 venues in this
-- corpus (7.2%) are conferences. Recording "absent from DOAJ" for a
-- conference would manufacture 628 venue flags that mean nothing about the
-- venue's legitimacy — the list simply has no opinion. Same for a lookup that
-- timed out: we did not learn that the venue is missing, we learned nothing.
--
-- So this procedure accepts the status the caller determined and does not
-- infer one, and the caller is responsible for passing UNKNOWN rather than
-- NOT_LISTED whenever absence is uninformative.
DROP PROCEDURE IF EXISTS sp_set_venue_listing;
DELIMITER //
CREATE PROCEDURE sp_set_venue_listing(
    IN p_venue_id   BIGINT UNSIGNED,
    IN p_list_name  VARCHAR(16),
    IN p_status     VARCHAR(16),
    IN p_source_url VARCHAR(1024)
)
BEGIN
    IF p_status NOT IN ('LISTED', 'NOT_LISTED', 'DELISTED', 'UNKNOWN') THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'status must be LISTED, NOT_LISTED, DELISTED or UNKNOWN';
    END IF;

    IF p_list_name NOT IN ('UGC_CARE', 'DOAJ', 'SCOPUS', 'WOS', 'PUBMED') THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'unknown list name';
    END IF;

    INSERT INTO venue_listing
        (venue_id, list_name, status, checked_date, source_url)
    VALUES
        (p_venue_id, p_list_name, p_status, CURRENT_DATE, p_source_url)
    ON DUPLICATE KEY UPDATE
        status       = VALUES(status),
        checked_date = CURRENT_DATE,
        source_url   = VALUES(source_url);
END //
DELIMITER ;

-- ----------------------------------------------------------------------------
-- Grants
-- ----------------------------------------------------------------------------
-- The application reads venue data to render a report; only the ingest and the
-- DOAJ refresh write it, and both run as tooling. ric_app already holds
-- SELECT on venue and venue_listing from migration 004, so the only new grant
-- needed is EXECUTE for the admin-triggered refresh path.
GRANT EXECUTE ON PROCEDURE ric.sp_set_venue_listing TO 'ric_app';

FLUSH PRIVILEGES;
