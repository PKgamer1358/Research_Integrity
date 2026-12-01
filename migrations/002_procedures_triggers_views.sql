-- ============================================================================
-- 002_procedures_triggers_views.sql
-- ============================================================================
-- The graded database layer: stored procedures, triggers, and views
-- (docs/05 §7, §8, §9). Roles and grants land separately in 003 because they are
-- environment-specific.
--
-- Every object below carries a comment explaining what it does and why it exists,
-- because docs/02 §6 requires that the owner be able to defend each one in a viva
-- without notes.
--
-- Re-runnable: each object is dropped before being created.
-- ============================================================================


-- ============================================================================
-- PART 1 — submission_reference: the missing pipeline handoff
-- ============================================================================
-- NOT in docs/05 §2's entity list. Added because the pipeline has no handoff
-- point without it.
--
-- docs/04 §4.2 describes Stage 2 (MATCHING) resolving each extracted reference to
-- a paper_id with a confidence score, and Stage 5 (SCORING) calling
-- sp_generate_report. But report_item has a FK to integrity_report, and
-- integrity_report is created BY sp_generate_report — so matched references have
-- nowhere to live between stage 2 and stage 5.
--
-- This table is that home: one row per extracted reference, carrying the match
-- result. sp_generate_report reads it and produces report_item rows from it.
--
-- It is a SECOND WEAK ENTITY, on submission: the PK (submission_id, ref_seq)
-- includes the owner's key, ref_seq alone is a partial key, and it cascades on
-- parent delete. Same construct as report_item, different owner.
DROP TABLE IF EXISTS submission_reference;
CREATE TABLE submission_reference (
  submission_id     BIGINT UNSIGNED NOT NULL,
  ref_seq           INT             NOT NULL,
  raw_reference     TEXT            NOT NULL,
  reference_type    ENUM('article','book','chapter','thesis','standard',
                         'web','dataset','unknown')
                                    NOT NULL DEFAULT 'unknown',
  paper_id          BIGINT UNSIGNED NULL,
  match_confidence  DECIMAL(4,3)    NULL,
  match_method      ENUM('doi_exact','crossref_biblio','s2_title',
                         'fuzzy_title','none')
                                    NOT NULL DEFAULT 'none',
  matched_at        DATETIME        NULL,
  PRIMARY KEY (submission_id, ref_seq),
  KEY idx_subref_paper (paper_id),
  CONSTRAINT fk_subref_submission FOREIGN KEY (submission_id)
    REFERENCES submission(submission_id) ON DELETE CASCADE,
  CONSTRAINT fk_subref_paper FOREIGN KEY (paper_id)
    REFERENCES paper(paper_id) ON DELETE SET NULL,
  CONSTRAINT chk_subref_confidence CHECK (match_confidence IS NULL
                                          OR match_confidence BETWEEN 0 AND 1)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


-- ============================================================================
-- PART 2 — TRIGGERS
-- ============================================================================

-- ----------------------------------------------------------------------------
-- trg_after_insert_retraction  (docs/05 §8.1)
-- ----------------------------------------------------------------------------
-- The functional trigger, and the one to demo live: insert a retraction for a
-- paper that an existing report references, then show the report flagged stale
-- and the audit row written, with the application doing nothing.
--
-- THREE THINGS WORTH DEFENDING HERE:
--
-- 1. REINSTATEMENT IS HANDLED. 162 Reinstatement rows exist in the real corpus
--    (docs/design/data-inspection.md §2). Flipping is_retracted only forward
--    would report a paper whose retraction was WITHDRAWN as retracted forever —
--    a false positive on a paper with nothing wrong with it. 'Correction'
--    deliberately does nothing: a correction is a normal part of the research
--    process, not an integrity problem.
--
-- 2. ONLY THE LATEST NOTICE WINS. A paper can be retracted in 2023 and reinstated
--    in 2024, or reinstated and then retracted again. The NOT EXISTS guard
--    applies the incoming notice only when no later notice already exists, so
--    out-of-order inserts cannot leave is_retracted wrong.
--
-- 3. BULK LOADS SKIP IT, DELIBERATELY. @ric_bulk_ingest lets the Retraction Watch
--    importer bypass the trigger. Firing it 72,831 times would run ~291,000
--    statements and write 72,831 audit rows, which is noise rather than an audit
--    trail. The importer sets the flag and calls the set-based
--    recompute_is_retracted() afterwards instead. The trigger is for incremental
--    change; the set-based function is for bulk.
DROP TRIGGER IF EXISTS trg_after_insert_retraction;
DELIMITER //
CREATE TRIGGER trg_after_insert_retraction
AFTER INSERT ON retraction
FOR EACH ROW
BEGIN
    DECLARE v_has_later_notice INT DEFAULT 0;

    IF @ric_bulk_ingest IS NULL OR @ric_bulk_ingest = 0 THEN

        -- Is there already a notice for this paper that is NEWER than the one
        -- just inserted? retraction_id breaks ties when dates are equal or NULL.
        SELECT COUNT(*) INTO v_has_later_notice
        FROM   retraction r
        WHERE  r.paper_id = NEW.paper_id
          AND  r.retraction_id <> NEW.retraction_id
          AND  (
                 r.retraction_date > NEW.retraction_date
                 OR (NEW.retraction_date IS NULL AND r.retraction_date IS NOT NULL)
                 OR (r.retraction_date <=> NEW.retraction_date
                     AND r.retraction_id > NEW.retraction_id)
               );

        IF v_has_later_notice = 0 THEN
            IF NEW.nature IN ('Retraction', 'Expression of concern') THEN
                UPDATE paper
                   SET is_retracted = TRUE, retraction_checked_at = NOW()
                 WHERE paper_id = NEW.paper_id;
            ELSEIF NEW.nature = 'Reinstatement' THEN
                UPDATE paper
                   SET is_retracted = FALSE, retraction_checked_at = NOW()
                 WHERE paper_id = NEW.paper_id;
            END IF;
            -- 'Correction' intentionally changes nothing.
        END IF;

        -- Every existing report citing this paper is now stale, whatever the
        -- nature, because its stored score was computed against the old facts.
        UPDATE integrity_report r
          JOIN report_item i ON i.report_id = r.report_id
           SET r.needs_recompute = TRUE
         WHERE i.paper_id = NEW.paper_id;

        INSERT INTO audit_log (action, entity, entity_id, detail)
        VALUES ('RETRACTION_INGESTED', 'paper', NEW.paper_id,
                CONCAT(NEW.nature, ' from ', NEW.source));

    END IF;
END //
DELIMITER ;


-- ----------------------------------------------------------------------------
-- trg_before_insert_report_item  (docs/05 §8.3)
-- ----------------------------------------------------------------------------
-- The no-false-clean guarantee, enforced by the DATABASE rather than only by
-- application code.
--
-- Rejects a CLEAN verdict whenever match_confidence is NULL or below the M1
-- threshold of 0.820. docs/00 non-negotiable #1: never show a green tick for
-- "we could not verify this". This trigger means that rule holds even if a future
-- code path forgets it, and it is a good thing to point at when asked where the
-- product's central promise is enforced.
--
-- The threshold is written in literally rather than read from config, on purpose:
-- changing it changes what the product claims, so it should require a migration
-- and a method_version bump, not a config edit nobody reviews (DECISIONS.md M1).
DROP TRIGGER IF EXISTS trg_before_insert_report_item;
DELIMITER //
CREATE TRIGGER trg_before_insert_report_item
BEFORE INSERT ON report_item
FOR EACH ROW
BEGIN
    IF NEW.verdict = 'CLEAN'
       AND (NEW.match_confidence IS NULL OR NEW.match_confidence < 0.820) THEN
        SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'CLEAN verdict requires match_confidence >= 0.820 (DECISIONS.md M1); use UNVERIFIABLE';
    END IF;
END //
DELIMITER ;


-- ----------------------------------------------------------------------------
-- trg_before_update_report_item
-- ----------------------------------------------------------------------------
-- The same guarantee on the UPDATE path. Without this, the BEFORE INSERT trigger
-- above is trivially bypassed: insert UNVERIFIABLE, then UPDATE it to CLEAN.
-- A rule enforced on only one of the two write paths is not enforced.
DROP TRIGGER IF EXISTS trg_before_update_report_item;
DELIMITER //
CREATE TRIGGER trg_before_update_report_item
BEFORE UPDATE ON report_item
FOR EACH ROW
BEGIN
    IF NEW.verdict = 'CLEAN'
       AND (NEW.match_confidence IS NULL OR NEW.match_confidence < 0.820) THEN
        SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'CLEAN verdict requires match_confidence >= 0.820 (DECISIONS.md M1); use UNVERIFIABLE';
    END IF;
END //
DELIMITER ;


-- ----------------------------------------------------------------------------
-- trg_audit_report_access  (docs/05 §8.2)
-- ----------------------------------------------------------------------------
-- Logs report views to audit_log. Implemented as a trigger on an access-recording
-- table rather than on integrity_report, because a SELECT cannot fire a trigger
-- in MySQL — there is no BEFORE SELECT. The application inserts one row into
-- report_access when a report is viewed, and this trigger derives the audit entry
-- from it.
--
-- Being able to explain WHY it is shaped this way ("MySQL has no SELECT trigger,
-- so read access is recorded by an explicit write") is a better answer than
-- claiming a SELECT trigger exists.
DROP TABLE IF EXISTS report_access;
CREATE TABLE report_access (
  access_id   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  report_id   BIGINT UNSIGNED NOT NULL,
  user_id     BIGINT UNSIGNED NULL,
  ip_hash     CHAR(64)        NULL,
  accessed_at DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (access_id),
  KEY idx_access_report_time (report_id, accessed_at),
  CONSTRAINT fk_access_report FOREIGN KEY (report_id)
    REFERENCES integrity_report(report_id) ON DELETE CASCADE,
  CONSTRAINT fk_access_user FOREIGN KEY (user_id)
    REFERENCES app_user(user_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

DROP TRIGGER IF EXISTS trg_audit_report_access;
DELIMITER //
CREATE TRIGGER trg_audit_report_access
AFTER INSERT ON report_access
FOR EACH ROW
BEGIN
    INSERT INTO audit_log (user_id, action, entity, entity_id, detail)
    VALUES (NEW.user_id, 'REPORT_VIEWED', 'integrity_report', NEW.report_id,
            CONCAT('viewed at ', NEW.accessed_at));
END //
DELIMITER ;


-- ============================================================================
-- PART 3 — STORED PROCEDURES
-- ============================================================================

-- ----------------------------------------------------------------------------
-- sp_ingest_paper  (docs/05 §7.2)
-- ----------------------------------------------------------------------------
-- Idempotent upsert of a paper, optionally with its venue. Returns the paper_id
-- through an OUT parameter.
--
-- Keeps upsert logic in one place rather than scattered across Python. The
-- LAST_INSERT_ID(paper_id) trick in the ON DUPLICATE KEY clause makes
-- LAST_INSERT_ID() return the EXISTING row's id on conflict, which is the
-- standard MySQL way to upsert-and-get-id in a single round trip.
--
-- COALESCE on update: a later payload with a missing field must not erase data an
-- earlier one supplied.
DROP PROCEDURE IF EXISTS sp_ingest_paper;
DELIMITER //
CREATE PROCEDURE sp_ingest_paper(
    IN  p_doi          VARCHAR(255),
    IN  p_openalex_id  VARCHAR(32),
    IN  p_title        VARCHAR(1000),
    IN  p_pub_year     SMALLINT,
    IN  p_venue_name   VARCHAR(512),
    IN  p_venue_issn   VARCHAR(9),
    IN  p_article_type VARCHAR(64),
    OUT p_paper_id     BIGINT UNSIGNED
)
BEGIN
    DECLARE v_venue_id BIGINT UNSIGNED DEFAULT NULL;

    -- Venue first, so the paper can reference it.
    IF p_venue_name IS NOT NULL AND p_venue_name <> '' THEN
        IF p_venue_issn IS NOT NULL AND p_venue_issn <> '' THEN
            INSERT INTO venue (name, issn_l)
            VALUES (p_venue_name, p_venue_issn)
            ON DUPLICATE KEY UPDATE venue_id = LAST_INSERT_ID(venue_id),
                                    name     = COALESCE(NULLIF(VALUES(name), ''), name);
            SET v_venue_id = LAST_INSERT_ID();
        ELSE
            -- No ISSN to deduplicate on, so match by name.
            SELECT venue_id INTO v_venue_id
            FROM   venue WHERE name = p_venue_name LIMIT 1;
            IF v_venue_id IS NULL THEN
                INSERT INTO venue (name) VALUES (p_venue_name);
                SET v_venue_id = LAST_INSERT_ID();
            END IF;
        END IF;
    END IF;

    IF p_doi IS NOT NULL AND p_doi <> '' THEN
        INSERT INTO paper (doi, openalex_id, title, pub_year, venue_id, article_type)
        VALUES (p_doi, p_openalex_id, p_title, p_pub_year, v_venue_id, p_article_type)
        ON DUPLICATE KEY UPDATE
            paper_id     = LAST_INSERT_ID(paper_id),
            openalex_id  = COALESCE(VALUES(openalex_id), openalex_id),
            title        = COALESCE(NULLIF(VALUES(title), ''), title),
            pub_year     = COALESCE(VALUES(pub_year), pub_year),
            venue_id     = COALESCE(VALUES(venue_id), venue_id),
            article_type = COALESCE(VALUES(article_type), article_type);
        SET p_paper_id = LAST_INSERT_ID();

    ELSEIF p_openalex_id IS NOT NULL AND p_openalex_id <> '' THEN
        INSERT INTO paper (doi, openalex_id, title, pub_year, venue_id, article_type)
        VALUES (NULL, p_openalex_id, p_title, p_pub_year, v_venue_id, p_article_type)
        ON DUPLICATE KEY UPDATE
            paper_id     = LAST_INSERT_ID(paper_id),
            title        = COALESCE(NULLIF(VALUES(title), ''), title),
            pub_year     = COALESCE(VALUES(pub_year), pub_year),
            venue_id     = COALESCE(VALUES(venue_id), venue_id),
            article_type = COALESCE(VALUES(article_type), article_type);
        SET p_paper_id = LAST_INSERT_ID();

    ELSE
        -- Neither identifier: cannot deduplicate, so insert fresh. The caller is
        -- responsible for avoiding repeat calls (the RW importer uses
        -- rw_record_id for exactly this).
        INSERT INTO paper (doi, openalex_id, title, pub_year, venue_id, article_type)
        VALUES (NULL, NULL, p_title, p_pub_year, v_venue_id, p_article_type);
        SET p_paper_id = LAST_INSERT_ID();
    END IF;
END //
DELIMITER ;


-- ----------------------------------------------------------------------------
-- sp_recompute_report_risk  (docs/05 §7.3)
-- ----------------------------------------------------------------------------
-- Applies DECISIONS.md A5c in SQL:
--
--     escalating = refs with verdict in (RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK)
--     bonus      = 0 if escalating <= 1 else LEAST(55, 5 * (escalating - 1))
--     score      = LEAST(100, max_penalty + bonus)
--
-- UNVERIFIABLE and NOT_APPLICABLE carry a penalty but do NOT escalate, because
-- RETRACTED is a factual claim about the paper whereas UNVERIFIABLE is a
-- statement about our own data coverage. Without that split, a clean
-- 300-reference bibliography with a normal 20% unverifiable rate would score
-- 100/CRITICAL — a false alarm on a paper with nothing wrong with it.
--
-- The same formula also exists in app/integrity/scoring.py. That duplication is
-- deliberate (the SQL version lets the whole rollup happen in one transaction)
-- and is made safe by a test that runs both implementations over identical data
-- and asserts they agree.
DROP PROCEDURE IF EXISTS sp_recompute_report_risk;
DELIMITER //
CREATE PROCEDURE sp_recompute_report_risk(IN p_report_id BIGINT UNSIGNED)
BEGIN
    DECLARE v_max_penalty INT DEFAULT 0;
    DECLARE v_escalating  INT DEFAULT 0;
    DECLARE v_bonus       INT DEFAULT 0;
    DECLARE v_score       INT DEFAULT 0;
    DECLARE v_band        VARCHAR(10);

    SELECT
        COALESCE(MAX(CASE i.verdict
                        WHEN 'RETRACTED'      THEN 45
                        WHEN 'CONCERN'        THEN 20
                        WHEN 'VENUE_FLAG'     THEN 15
                        WHEN 'CHAIN_RISK'     THEN 15
                        WHEN 'UNVERIFIABLE'   THEN 5
                        ELSE 0
                     END), 0),
        COALESCE(SUM(i.verdict IN ('RETRACTED','CONCERN','VENUE_FLAG','CHAIN_RISK')), 0)
      INTO v_max_penalty, v_escalating
      FROM report_item i
     WHERE i.report_id = p_report_id;

    IF v_escalating <= 1 THEN
        SET v_bonus = 0;
    ELSE
        SET v_bonus = LEAST(55, 5 * (v_escalating - 1));
    END IF;

    SET v_score = LEAST(100, v_max_penalty + v_bonus);

    SET v_band = CASE
                    WHEN v_score <= 15 THEN 'LOW'
                    WHEN v_score <= 40 THEN 'MODERATE'
                    WHEN v_score <= 70 THEN 'HIGH'
                    ELSE 'CRITICAL'
                 END;

    UPDATE integrity_report
       SET summary_risk_score = v_score,
           risk_band          = v_band,
           needs_recompute    = FALSE,
           recomputed_at      = NOW()
     WHERE report_id = p_report_id;
END //
DELIMITER ;


-- ----------------------------------------------------------------------------
-- sp_generate_report  (docs/05 §7.1) — THE TRANSACTION SHOWCASE
-- ----------------------------------------------------------------------------
-- Produces a complete integrity report for one submission, inside ONE
-- transaction, with EXIT HANDLER + ROLLBACK + RESIGNAL.
--
-- WHY A SINGLE TRANSACTION: a half-written report is worse than no report. A user
-- shown 12 of their 50 references, with no indication the other 38 were never
-- assessed, would reasonably conclude the missing ones are fine. Atomicity here
-- is a correctness property of the product, not just a database nicety.
--
-- DEMO IT BY FORCING A FAILURE: pass a max_depth of 9 (outside the CHECK range on
-- integrity_report.max_depth_used) and show that afterwards NO report row and NO
-- report_item rows exist, and the submission is marked FAILED_SCORING.
--
-- WHY RESIGNAL: after rolling back and recording the failure, the error is
-- re-raised so the caller learns the job failed. Swallowing it would leave the
-- Python worker believing the report was produced.
--
-- WHY THE CHAIN TRAVERSAL IS SET-BASED, NOT A CURSOR: docs/05 §7.1 sketches a
-- cursor over the submission's references. A MULTI-ROOT recursive CTE does the
-- same work in one statement — it seeds the anchor with every matched reference at
-- once, carries root_paper_id through the recursion, and dedups per root. One
-- query instead of N. sp_recompute_stale_reports below uses a cursor where one is
-- genuinely unavoidable.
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
        -- Outside the rolled-back transaction, so this survives.
        UPDATE submission
           SET status = 'FAILED_SCORING', completed_at = NOW()
         WHERE submission_id = p_submission_id;
        RESIGNAL;
    END;

    -- Freshness stamp: the age of the retraction snapshot this report was built
    -- against. docs/00 non-negotiable #5 — a report generated against a
    -- three-week-old snapshot is wrong in a way the user cannot detect.
    SELECT MAX(finished_at) INTO v_asof
      FROM ingest_run
     WHERE job_name = 'retraction_watch_ingest' AND outcome = 'SUCCESS';

    -- A deterministic 26-char stand-in for a ULID. Python mints real ULIDs; this
    -- keeps the column populated when the procedure is called directly, as it is
    -- in tests and in the viva demo.
    SET v_public_id = UPPER(LPAD(CONCAT('R', p_submission_id), 26, '0'));

    START TRANSACTION;

        INSERT INTO integrity_report
            (submission_id, public_id, max_depth_used, rw_data_asof, method_version)
        VALUES
            (p_submission_id, v_public_id, p_max_depth, v_asof, 'v1');

        SET v_report_id = LAST_INSERT_ID();

        -- ── Step 1: one report_item per submitted reference ────────────────
        -- Verdict assigned in DECISIONS.md A2b severity order. The UNVERIFIABLE
        -- test comes FIRST because nothing can be asserted about a reference we
        -- did not confidently match — and a default of CLEAN there is exactly the
        -- bug docs/16 rule 7 forbids.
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
                WHEN sr.paper_id IS NULL
                     OR sr.match_confidence IS NULL
                     OR sr.match_confidence < 0.820
                    THEN 'UNVERIFIABLE'
                WHEN p.is_retracted = TRUE
                     AND (SELECT r.nature
                            FROM retraction r
                           WHERE r.paper_id = p.paper_id
                           ORDER BY r.retraction_date DESC, r.retraction_id DESC
                           LIMIT 1) = 'Retraction'
                    THEN 'RETRACTED'
                WHEN p.is_retracted = TRUE
                    THEN 'CONCERN'
                WHEN sr.reference_type IN ('book','chapter','standard','web','dataset')
                    THEN 'NOT_APPLICABLE'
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
        -- Seeds the anchor with EVERY matched reference at once and carries
        -- root_paper_id through the recursion, so a single statement computes the
        -- per-reference chain for the whole submission. MIN(depth) dedup is
        -- GROUPed BY root, so each reference's chain is deduped independently.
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
        -- Only CLEAN is upgraded. RETRACTED, CONCERN and VENUE_FLAG all outrank
        -- CHAIN_RISK in the DECISIONS.md A2b severity order, so they stand.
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

        -- ── Step 5: nodes visited, for the budget record ──────────────────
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


-- ----------------------------------------------------------------------------
-- sp_recompute_stale_reports — the cursor
-- ----------------------------------------------------------------------------
-- Walks every report flagged needs_recompute by trg_after_insert_retraction and
-- recomputes its score.
--
-- A CURSOR IS GENUINELY NECESSARY HERE, which is why this is the one place that
-- uses one. The body must CALL a stored procedure per row, and a procedure call
-- cannot be expressed set-based — unlike the chain traversal in
-- sp_generate_report, which a multi-root CTE handles in a single statement. Using
-- a cursor where a set operation would do is a performance bug; using one here is
-- the only option.
--
-- NOT FOUND handler with a done flag is the standard MySQL cursor idiom: the
-- handler fires when FETCH runs past the last row.
DROP PROCEDURE IF EXISTS sp_recompute_stale_reports;
DELIMITER //
CREATE PROCEDURE sp_recompute_stale_reports(OUT p_recomputed INT)
BEGIN
    DECLARE v_done      INT DEFAULT 0;
    DECLARE v_report_id BIGINT UNSIGNED;
    DECLARE cur_stale CURSOR FOR
        SELECT report_id FROM integrity_report WHERE needs_recompute = TRUE;
    DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done = 1;

    SET p_recomputed = 0;

    OPEN cur_stale;
    read_loop: LOOP
        FETCH cur_stale INTO v_report_id;
        IF v_done = 1 THEN
            LEAVE read_loop;
        END IF;
        CALL sp_recompute_report_risk(v_report_id);
        SET p_recomputed = p_recomputed + 1;
    END LOOP;
    CLOSE cur_stale;
END //
DELIMITER ;


-- ============================================================================
-- PART 4 — VIEWS
-- ============================================================================

-- ----------------------------------------------------------------------------
-- ric_current_user_id() — the indirection MySQL forces on us
-- ----------------------------------------------------------------------------
-- Returns the session's acting user id, read from @ric_user_id.
--
-- WHY THIS FUNCTION EXISTS AT ALL — worth knowing, because it looks like
-- pointless indirection until you hit the error:
--
--   MySQL REJECTS a user variable inside a view definition. Writing
--   `WHERE s.user_id = @ric_user_id` directly in CREATE VIEW fails with
--   ERROR 1351 "View's SELECT contains a variable or parameter". Views also
--   cannot take parameters. But views CAN call stored functions, and a function
--   CAN read a session variable — so the function is the only way to get a
--   per-session value into a view's WHERE clause.
--
-- NOT DETERMINISTIC because the return value depends on session state, not on
-- arguments. NO SQL because it reads no tables. Declaring it DETERMINISTIC would
-- let the optimiser cache the first value it sees, which would be a security bug:
-- one user's id could be reused for another user's query.
DROP FUNCTION IF EXISTS ric_current_user_id;
CREATE FUNCTION ric_current_user_id() RETURNS BIGINT UNSIGNED
NOT DETERMINISTIC NO SQL
RETURN @ric_user_id;


-- ----------------------------------------------------------------------------
-- v_user_reports  (docs/05 §9) — row-level isolation
-- ----------------------------------------------------------------------------
-- The graded role-restricted view. A user sees only their own reports.
--
-- The ownership filter lives INSIDE the view's SQL, reading the session's acting
-- user through ric_current_user_id() above. That satisfies docs/12 §3
-- ("ownership enforced in the SQL WHERE clause, never post-filtered") — the
-- application cannot forget to apply it, because it is not the application's job.
--
-- IT FAILS SAFE. With @ric_user_id unset the function returns NULL,
-- `s.user_id = NULL` evaluates to NULL, and the view yields ZERO rows — not every
-- user's rows. A forgotten assignment produces an empty page, which is visible
-- and harmless. The alternative design (view exposes user_id, application adds
-- WHERE) leaks every user's reports on the same mistake.
--
-- DEMO: SET @ric_user_id = <A>; SELECT * FROM v_user_reports;  -- only A's rows
--       SET @ric_user_id = <B>; SELECT * FROM v_user_reports;  -- only B's rows
--       SET @ric_user_id = NULL; SELECT * FROM v_user_reports; -- empty
DROP VIEW IF EXISTS v_user_reports;
CREATE VIEW v_user_reports AS
SELECT  r.report_id,
        r.public_id          AS report_public_id,
        r.summary_risk_score,
        r.risk_band,
        r.is_partial,
        r.needs_recompute,
        r.method_version,
        r.rw_data_asof,
        r.created_at         AS report_created_at,
        s.submission_id,
        s.public_id          AS submission_public_id,
        s.user_id,
        s.source_kind,
        s.reference_count,
        s.status             AS submission_status
FROM    integrity_report r
JOIN    submission s ON s.submission_id = r.submission_id
WHERE   s.user_id = ric_current_user_id();


-- ----------------------------------------------------------------------------
-- v_report_summary  (docs/05 §9)
-- ----------------------------------------------------------------------------
-- One row per report with per-verdict counts, so the report header renders from a
-- single query instead of N+1 (one per verdict chip).
--
-- Not owner-scoped: it is joined to v_user_reports or filtered by report_id by
-- the caller. Keeping authorisation in ONE view rather than duplicating it across
-- every view means there is one place to audit.
DROP VIEW IF EXISTS v_report_summary;
CREATE VIEW v_report_summary AS
SELECT  r.report_id,
        r.public_id,
        r.summary_risk_score,
        r.risk_band,
        r.is_partial,
        r.needs_recompute,
        r.rw_data_asof,
        r.nodes_visited,
        r.max_depth_used,
        COUNT(i.item_seq)                                        AS total_items,
        COALESCE(SUM(i.verdict = 'RETRACTED'), 0)                AS n_retracted,
        COALESCE(SUM(i.verdict = 'CONCERN'), 0)                  AS n_concern,
        COALESCE(SUM(i.verdict = 'VENUE_FLAG'), 0)               AS n_venue_flag,
        COALESCE(SUM(i.verdict = 'CHAIN_RISK'), 0)               AS n_chain_risk,
        COALESCE(SUM(i.verdict = 'CLEAN'), 0)                    AS n_clean,
        COALESCE(SUM(i.verdict = 'UNVERIFIABLE'), 0)             AS n_unverifiable,
        COALESCE(SUM(i.verdict = 'NOT_APPLICABLE'), 0)           AS n_not_applicable,
        COALESCE(MAX(i.risk_score), 0)                           AS worst_item_risk,
        -- Coverage, reported separately from verdict. 41% of real works have no
        -- reference data in OpenAlex (data-inspection.md §10.1), so "no risky
        -- citations found" and "we hold no citation data" must be distinguishable.
        COALESCE(SUM(i.refs_data_available), 0)                  AS n_with_refs_data
FROM    integrity_report r
LEFT JOIN report_item i ON i.report_id = r.report_id
GROUP BY r.report_id;


-- ----------------------------------------------------------------------------
-- v_venue_risk  (docs/05 §9)
-- ----------------------------------------------------------------------------
-- Per-venue aggregate: how many papers we hold, how many are retracted, and the
-- venue's external-list status.
--
-- IMPORTANT POSITIONING CONSTRAINT: DECISIONS.md G4 forbids publishing venue
-- rankings, and G1 forbids the words "predatory", "fraudulent" or "misconduct" as
-- our own claim. This view therefore reports COUNTS and LIST MEMBERSHIP — facts
-- traceable to a source — and deliberately computes no risk label or ranking. It
-- backs an internal admin page, not a public league table.
DROP VIEW IF EXISTS v_venue_risk;
CREATE VIEW v_venue_risk AS
SELECT  v.venue_id,
        v.name                                              AS venue_name,
        v.issn_l,
        v.publisher,
        v.venue_kind,
        COUNT(DISTINCT p.paper_id)                          AS papers_held,
        COALESCE(SUM(p.is_retracted), 0)                    AS papers_retracted,
        MAX(CASE WHEN vl.list_name = 'UGC_CARE' THEN vl.status END) AS ugc_care_status,
        MAX(CASE WHEN vl.list_name = 'DOAJ'     THEN vl.status END) AS doaj_status,
        MAX(CASE WHEN vl.list_name = 'SCOPUS'   THEN vl.status END) AS scopus_status
FROM    venue v
LEFT JOIN paper p          ON p.venue_id = v.venue_id
LEFT JOIN venue_listing vl ON vl.venue_id = v.venue_id
GROUP BY v.venue_id;
