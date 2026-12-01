-- ============================================================================
-- 005_fix_verdict_case_order.sql
-- ============================================================================
-- Fixes the CASE ordering in sp_generate_report so NOT_APPLICABLE is decided
-- BEFORE the match gate.
--
-- THE BUG, found by running the submission pipeline end to end rather than by
-- reading: a pasted reference list containing
--
--     [6] Kumar R. A Handbook of Statistical Methods, 3rd edition. Springer, 2015.
--     [8] ISO 9001:2015 Quality management systems - Requirements.
--
-- produced UNVERIFIABLE for both. Extraction had correctly classified them as
-- `book` and `standard`, and the pipeline deliberately does not attempt to
-- match a non-retractable type — there is nothing to gain and a real chance of
-- a spurious title hit against an unrelated article. So both arrived with
-- paper_id NULL, and the original CASE tested the match gate first:
--
--     WHEN paper_id IS NULL OR confidence < 0.820  THEN 'UNVERIFIABLE'   <-- fired
--     ...
--     WHEN reference_type IN ('book', ...)         THEN 'NOT_APPLICABLE' <-- never reached
--
-- WHY THAT IS WRONG, and not merely cosmetic: the two verdicts make different
-- claims. UNVERIFIABLE means "we could not check this". NOT_APPLICABLE means
-- "this is not the kind of work a retraction notice applies to". Telling a user
-- their statistics textbook "could not be verified" invites them to go and
-- verify something that was never in question, and it inflates the
-- could-not-verify count that the report header leads with.
--
-- REFERENCE TYPE IS KNOWABLE WITHOUT RESOLVING THE PAPER. "Smith, A Handbook of
-- X, 3rd ed." is a book whether or not we ever match it, so the type test does
-- not depend on the match gate and must precede it. app/integrity/scoring.py's
-- gate_verdict_on_match() already carries exactly this exemption; the procedure
-- simply never got it, so the Python and SQL halves of the same rule disagreed.
--
-- RETRACTED and CONCERN still outrank NOT_APPLICABLE (DECISIONS.md A2b), so a
-- retracted book reads RETRACTED. Those two now test the match gate inline
-- rather than relying on an earlier branch to have filtered weak matches out.
--
-- docs/05 §12 forbids editing an applied migration, so 002's definition stays
-- as it was and this migration replaces the procedure.
-- ============================================================================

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

      -- ── Step 1: one report_item per submitted reference ────────────────
      -- CASE order is DECISIONS.md A2b severity, with one exception that this
      -- migration exists to introduce: the reference-type test sits above the
      -- match gate, because type is knowable from the reference text without
      -- resolving which paper it is.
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
              -- RETRACTED and CONCERN require a CONFIDENT match, so each tests
              -- the gate inline. Asserting a retraction against a reference we
              -- have not identified would be a claim about a different paper.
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

              -- MOVED ABOVE THE MATCH GATE. A book is a book whether or not we
              -- matched it, and "could not verify" is the wrong thing to tell
              -- someone about their textbook.
              WHEN sr.reference_type IN ('book','chapter','standard','web','dataset')
                  THEN 'NOT_APPLICABLE'

              -- The match gate. Nothing below this point may assert anything
              -- about a paper, so everything that does sits above it.
              WHEN sr.paper_id IS NULL
                   OR sr.match_confidence IS NULL
                   OR sr.match_confidence < 0.820
                  THEN 'UNVERIFIABLE'

              WHEN p.venue_id IS NOT NULL
                   AND EXISTS (SELECT 1 FROM venue_listing vl
                                WHERE vl.venue_id = p.venue_id
                                  AND vl.list_name = 'UGC_CARE'
                                  AND vl.status IN ('NOT_LISTED','DELISTED'))
                  THEN 'VENUE_FLAG'

              ELSE 'CLEAN'
          END,
          sr.match_confidence,
          sr.match_method,
          (p.refs_fetched_at IS NOT NULL)
      FROM submission_reference sr
      LEFT JOIN paper p ON p.paper_id = sr.paper_id
      WHERE sr.submission_id = p_submission_id;

      -- ── Step 2: chain risk, one multi-root recursive CTE ──────────────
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

      -- ── Step 3: promote CLEAN to CHAIN_RISK where the chain is dirty ──
      -- Only CLEAN is promoted. RETRACTED, CONCERN and VENUE_FLAG all outrank
      -- CHAIN_RISK, and NOT_APPLICABLE / UNVERIFIABLE must not acquire a
      -- finding about a paper they do not claim to have identified.
      UPDATE report_item i
         SET i.verdict = 'CHAIN_RISK'
       WHERE i.report_id = v_report_id
         AND i.verdict = 'CLEAN'
         AND (i.chain_retracted_d1 + i.chain_retracted_d2
              + i.chain_retracted_d3) > 0;

      -- ── Step 4: per-item risk score ───────────────────────────────────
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

      -- ── Step 5: nodes visited ─────────────────────────────────────────
      UPDATE integrity_report r
         SET r.nodes_visited = (
               SELECT COALESCE(SUM(i.chain_total_d1 + i.chain_total_d2
                                   + i.chain_total_d3), 0)
                 FROM report_item i WHERE i.report_id = v_report_id
             )
       WHERE r.report_id = v_report_id;

      -- ── Step 6: report-level rollup (DECISIONS.md A5c) ────────────────
      CALL sp_recompute_report_risk(v_report_id);

      UPDATE submission
         SET status = 'COMPLETE', progress_pct = 100, completed_at = NOW()
       WHERE submission_id = p_submission_id;

    COMMIT;
END //
DELIMITER ;
