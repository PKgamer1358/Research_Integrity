-- ============================================================================
-- Migration 011: Journal indexing provenance columns on venue_listing
-- ============================================================================
-- Preserves the 4-parameter sp_set_venue_listing signature while adding
-- source_name, source_pub_date, ingested_at, and verified_at so imported
-- UGC-CARE snapshots and live DOAJ checks record full audit provenance.

ALTER TABLE venue_listing
  ADD COLUMN source_name     VARCHAR(255) NULL AFTER source_url,
  ADD COLUMN source_pub_date DATE         NULL AFTER source_name,
  ADD COLUMN ingested_at     TIMESTAMP    NULL AFTER source_pub_date,
  ADD COLUMN verified_at     TIMESTAMP    NULL AFTER ingested_at;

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
        (venue_id, list_name, status, checked_date, source_url, verified_at)
    VALUES
        (p_venue_id, p_list_name, p_status, CURRENT_DATE, p_source_url, CURRENT_TIMESTAMP)
    ON DUPLICATE KEY UPDATE
        status       = VALUES(status),
        checked_date = CURRENT_DATE,
        source_url   = VALUES(source_url),
        verified_at  = CURRENT_TIMESTAMP;
END //
DELIMITER ;
