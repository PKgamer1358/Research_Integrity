-- ============================================================================
-- Migration 012: Historical UGC-CARE coverage periods, ISSN indexes & VENUE_FLAG
-- ============================================================================
-- 1. Stores historical UGC-CARE coverage_start_date, coverage_end_date,
--    coverage_raw, ugc_sr_no, and journal_url on venue_listing.
-- 2. Indexes journal.print_issn and journal.electronic_issn for exact lookup.
-- 3. Updates v_venue_risk with historical coverage dates.
-- 4. Updates sp_generate_report so VENUE_FLAG triggers ONLY on DELISTED or
--    expired coverage period — never merely because a journal is absent from
--    the historical 1,474-journal snapshot.

ALTER TABLE venue_listing
  ADD COLUMN coverage_start_date DATE          NULL AFTER verified_at,
  ADD COLUMN coverage_end_date   DATE          NULL AFTER coverage_start_date,
  ADD COLUMN coverage_raw        VARCHAR(255)  NULL AFTER coverage_end_date,
  ADD COLUMN ugc_sr_no           INT UNSIGNED  NULL AFTER coverage_raw,
  ADD COLUMN journal_url         VARCHAR(1024) NULL AFTER ugc_sr_no;

CREATE INDEX idx_journal_print_issn ON journal (print_issn);
CREATE INDEX idx_journal_electronic_issn ON journal (electronic_issn);

DROP VIEW IF EXISTS v_venue_risk;
CREATE VIEW v_venue_risk AS
SELECT  v.venue_id,
        v.name                                              AS venue_name,
        v.issn_l,
        v.publisher,
        v.venue_kind,
        COUNT(DISTINCT p.paper_id)                          AS papers_held,
        COALESCE(SUM(p.is_retracted), 0)                    AS papers_retracted,
        MAX(CASE WHEN vl.list_name = 'UGC_CARE' THEN vl.status END)              AS ugc_care_status,
        MAX(CASE WHEN vl.list_name = 'UGC_CARE' THEN vl.coverage_start_date END) AS ugc_coverage_start,
        MAX(CASE WHEN vl.list_name = 'UGC_CARE' THEN vl.coverage_end_date END)   AS ugc_coverage_end,
        MAX(CASE WHEN vl.list_name = 'DOAJ'     THEN vl.status END)              AS doaj_status,
        MAX(CASE WHEN vl.list_name = 'SCOPUS'   THEN vl.status END)              AS scopus_status
FROM    venue v
LEFT JOIN paper p          ON p.venue_id = v.venue_id
LEFT JOIN venue_listing vl ON vl.venue_id = v.venue_id
GROUP BY v.venue_id;

DROP PROCEDURE IF EXISTS sp_generate_report;
DELIMITER //
CREATE PROCEDURE sp_generate_report(
    IN p_submission_id BIGINT UNSIGNED,
    IN p_max_depth     TINYINT
)
BEGIN
    DECLARE v_report_id BIGINT UNSIGNED;
    DECLARE v_public_id CHAR(26);
    DECLARE v_asof      DATETIME;

    DECLARE EXIT HANDLER FOR SQLEXCEPTION
    BEGIN
        ROLLBACK;
        UPDATE submission
           SET status = 'FAILED_SCORING', completed_at = NOW()
         WHERE submission_id = p_submission_id;
        RESIGNAL;
    END;

    IF p_max_depth IS NULL OR p_max_depth < 1 OR p_max_depth > 5 THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'p_max_depth must be between 1 and 5';
    END IF;

    SELECT MAX(finished_at) INTO v_asof
      FROM ingest_run
     WHERE job_name = 'retraction_watch_ingest' AND outcome = 'SUCCESS';

    SET v_public_id = UPPER(LPAD(CONCAT('R', p_submission_id), 26, '0'));

    START TRANSACTION;

      INSERT INTO integrity_report
          (submission_id, public_id, max_depth_used, rw_data_asof, method_version)
      VALUES
          (p_submission_id, v_public_id, p_max_depth, v_asof, 'v1');
      SET v_report_id = LAST_INSERT_ID();

      INSERT INTO report_item
          (report_id, item_seq, paper_id, raw_reference, reference_type,
           verdict, match_confidence, match_method, refs_data_available)
      SELECT
          v_report_id,
          sr.ref_seq,
          sr.paper_id,
          sr.raw_reference,
          sr.reference_type,
          CASE
              WHEN sr.paper_id IS NOT NULL
                   AND sr.match_confidence IS NOT NULL
                   AND sr.match_confidence >= 0.820
                   AND p.is_retracted = TRUE
                   AND (SELECT r.nature
                          FROM retraction r
                         WHERE r.paper_id = p.paper_id
                         ORDER BY r.retraction_date DESC, r.retraction_id DESC
                         LIMIT 1) = 'Retraction'
                  THEN 'RETRACTED'

              WHEN sr.paper_id IS NOT NULL
                   AND sr.match_confidence IS NOT NULL
                   AND sr.match_confidence >= 0.820
                   AND p.is_retracted = TRUE
                  THEN 'CONCERN'

              WHEN sr.reference_type IN ('book','chapter','thesis','standard','web','dataset')
                  THEN 'NOT_APPLICABLE'

              WHEN sr.paper_id IS NULL
                   OR sr.match_confidence IS NULL
                   OR sr.match_confidence < 0.820
                  THEN 'UNVERIFIABLE'

              WHEN p.venue_id IS NOT NULL
                   AND EXISTS (
                       SELECT 1 FROM venue_listing vl
                        WHERE vl.venue_id = p.venue_id
                          AND vl.list_name = 'UGC_CARE'
                          AND (
                              vl.status = 'DELISTED'
                              OR (
                                  vl.coverage_end_date IS NOT NULL
                                  AND p.pub_year IS NOT NULL
                                  AND YEAR(vl.coverage_end_date) < p.pub_year
                              )
                          )
                   )
                  THEN 'VENUE_FLAG'

              ELSE 'CLEAN'
          END,
          sr.match_confidence,
          sr.match_method,
          (p.refs_fetched_at IS NOT NULL)
      FROM submission_reference sr
      LEFT JOIN paper p ON p.paper_id = sr.paper_id
      WHERE sr.submission_id = p_submission_id;

      UPDATE report_item i
      JOIN (
          WITH RECURSIVE chain AS (
              SELECT  sr.paper_id AS root_paper_id,
                      sr.paper_id,
                      pa.is_retracted,
                      0 AS depth
              FROM    submission_reference sr
              JOIN    paper pa ON pa.paper_id = sr.paper_id
              WHERE   sr.submission_id = p_submission_id
                AND   sr.paper_id IS NOT NULL

              UNION ALL

              SELECT  ch.root_paper_id,
                      c.cited_paper_id,
                      cited.is_retracted,
                      ch.depth + 1
              FROM    chain ch
              JOIN    citation c     ON c.citing_paper_id = ch.paper_id
              JOIN    paper    cited ON cited.paper_id    = c.cited_paper_id
              WHERE   ch.depth < p_max_depth
          ),
          deduped AS (
              SELECT   root_paper_id,
                       paper_id,
                       MIN(depth) AS depth,
                       MAX(is_retracted) AS is_retracted
              FROM     chain
              WHERE    depth > 0
              GROUP BY root_paper_id, paper_id
          )
          SELECT root_paper_id,
                 COALESCE(SUM(depth = 1 AND is_retracted), 0) AS r1,
                 COALESCE(SUM(depth = 2 AND is_retracted), 0) AS r2,
                 COALESCE(SUM(depth = 3 AND is_retracted), 0) AS r3,
                 COALESCE(SUM(depth = 1), 0) AS t1,
                 COALESCE(SUM(depth = 2), 0) AS t2,
                 COALESCE(SUM(depth = 3), 0) AS t3
          FROM   deduped
          GROUP BY root_paper_id
      ) AS ch ON ch.root_paper_id = i.paper_id
         SET i.chain_retracted_d1 = ch.r1,
             i.chain_retracted_d2 = ch.r2,
             i.chain_retracted_d3 = ch.r3,
             i.chain_total_d1     = ch.t1,
             i.chain_total_d2     = ch.t2,
             i.chain_total_d3     = ch.t3
       WHERE i.report_id = v_report_id;

      UPDATE report_item i
         SET i.verdict = 'CHAIN_RISK'
       WHERE i.report_id = v_report_id
         AND i.verdict = 'CLEAN'
         AND (i.chain_retracted_d1 + i.chain_retracted_d2
              + i.chain_retracted_d3) > 0;

      UPDATE report_item i
         SET i.risk_score = CASE i.verdict
                               WHEN 'RETRACTED'    THEN 45
                               WHEN 'CONCERN'      THEN 20
                               WHEN 'VENUE_FLAG'   THEN 15
                               WHEN 'CHAIN_RISK'   THEN 15
                               WHEN 'UNVERIFIABLE' THEN 5
                               ELSE 0
                            END
       WHERE i.report_id = v_report_id;

      UPDATE integrity_report r
         SET r.nodes_visited = (
               SELECT COALESCE(SUM(i.chain_total_d1 + i.chain_total_d2
                                   + i.chain_total_d3), 0)
                 FROM report_item i WHERE i.report_id = v_report_id
             )
       WHERE r.report_id = v_report_id;

      CALL sp_recompute_report_risk(v_report_id);

      UPDATE submission
         SET status = 'COMPLETE', progress_pct = 100, completed_at = NOW()
       WHERE submission_id = p_submission_id;

    COMMIT;
END //
DELIMITER ;

GRANT EXECUTE ON PROCEDURE ric.sp_generate_report TO 'ric_web';
GRANT EXECUTE ON PROCEDURE ric.sp_generate_report TO 'ric_app';
