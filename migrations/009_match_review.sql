-- ============================================================================
-- 009_match_review.sql
-- ============================================================================
-- The low-confidence review queue (docs/07 §6, docs/10 §2.10).
--
-- WHAT THE QUEUE IS. The matcher resolves a reference to a paper with a
-- confidence score, and DECISIONS.md M1 draws the line at 0.820. Below it the
-- verdict is UNVERIFIABLE no matter what the sources say, because asserting a
-- retraction against a reference we have not identified is a claim about a
-- different paper. But a match at 0.74 is not noise — it is usually right and
-- occasionally wrong, and the only thing that can tell them apart is a person
-- looking at the reference string beside the candidate title.
--
-- WHY THE DECISIONS GO IN THEIR OWN TABLE rather than mutating
-- submission_reference in place. Two reasons, and the second is the one that
-- matters:
--
--   1. A review is a fact about who judged what and when. Overwriting the
--      matcher's output would destroy the question the reviewer answered.
--
--   2. THESE ROWS ARE THE GROUND TRUTH FOR THE THRESHOLD. docs/06 §3.2 asks
--      for 0.820 to be justified with a measured false-positive and
--      false-negative rate, and DECISIONS.md M1 still records that as open.
--      Every review is one labelled example: a confidence score paired with a
--      human verdict on whether the match was real. Keeping the observed
--      confidence alongside the decision means that after enough reviews the
--      error rate at any candidate threshold can be computed from this table
--      directly — "at 0.82 we get 4% false matches and 9% unnecessary
--      unverifiables" stops being a sentence to write and becomes a query to
--      run.
--
-- That is also why observed_confidence and paper_id_at_review are snapshotted
-- rather than joined at read time. Re-running the matcher later, or improving
-- it, would otherwise silently rewrite the history of what each reviewer was
-- actually shown.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- human_verified — how a confirmation takes effect
-- ----------------------------------------------------------------------------
-- A separate flag rather than raising match_confidence to 1.000. Overwriting
-- the score would destroy the measurement described above: the whole value of
-- a review is the pair (what the matcher scored, what the human decided), and
-- a confirmed match whose recorded confidence has been edited to 1.000 is no
-- longer evidence of anything.
--
-- Default 0, so nothing is treated as verified by accident. The gate in
-- sp_generate_report is unchanged by this migration and still tests only the
-- numeric threshold; what this flag changes is that a LATER submission of the
-- same reference, and any re-check of this one, can treat the pairing as
-- settled. Re-verdicting an already-generated report in place is deliberately
-- not done here — see the note on sp_apply_match_review below.
ALTER TABLE submission_reference
    ADD COLUMN human_verified TINYINT(1) NOT NULL DEFAULT 0
        COMMENT 'A reviewer confirmed this paper_id despite a sub-threshold score';

CREATE TABLE match_review (
    review_id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,

    -- The reference being judged. Composite FK, because
    -- submission_reference's primary key is (submission_id, ref_seq) — it is
    -- a weak entity with no identifier of its own.
    submission_id       BIGINT UNSIGNED NOT NULL,
    ref_seq             INT             NOT NULL,

    decision            ENUM('CONFIRMED','REJECTED') NOT NULL,

    -- SET NULL, not CASCADE. The same argument as audit_log: a reviewer
    -- deleting their account must not erase the decisions they made, because
    -- those decisions are the labels the threshold is measured against and
    -- other people's reports were affected by them. The judgement survives
    -- de-identified.
    reviewed_by         BIGINT UNSIGNED DEFAULT NULL,
    reviewed_at         DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,

    -- Snapshotted at review time. See the header: joining these at read time
    -- would let a later re-match rewrite what the reviewer was shown.
    observed_confidence DECIMAL(4,3)    DEFAULT NULL,
    paper_id_at_review  BIGINT UNSIGNED DEFAULT NULL,

    note                VARCHAR(500)    DEFAULT NULL,

    PRIMARY KEY (review_id),

    -- The queue reads "has this reference been reviewed", so the lookup is by
    -- reference. Not UNIQUE: a decision can be revisited, and the history of
    -- a changed mind is itself worth keeping.
    KEY idx_review_reference (submission_id, ref_seq),
    KEY idx_review_reviewer (reviewed_by),
    KEY idx_review_decided (reviewed_at),

    CONSTRAINT fk_review_reference
        FOREIGN KEY (submission_id, ref_seq)
        REFERENCES submission_reference (submission_id, ref_seq)
        ON DELETE CASCADE,
    CONSTRAINT fk_review_reviewer
        FOREIGN KEY (reviewed_by) REFERENCES app_user (user_id)
        ON DELETE SET NULL,

    -- A confidence outside 0..1 means the snapshot was taken from the wrong
    -- column, which would quietly poison the error-rate measurement.
    CONSTRAINT chk_review_confidence
        CHECK (observed_confidence IS NULL
               OR (observed_confidence >= 0 AND observed_confidence <= 1))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- v_review_queue — what a reviewer sees
-- ----------------------------------------------------------------------------
-- A view rather than a query in the application, so the definition of "needs
-- review" lives in one place. It is deliberately NOT owner-scoped like
-- v_user_reports: reviewing is an administrative act across all users'
-- submissions, and the route that reads this is behind an explicit role check
-- (docs/12 §3). The view carries the reference text and the candidate title
-- because those two strings side by side ARE the review.
DROP VIEW IF EXISTS v_review_queue;
CREATE VIEW v_review_queue AS
SELECT  sr.submission_id,
        sr.ref_seq,
        sr.raw_reference,
        sr.reference_type,
        sr.match_confidence,
        sr.match_method,
        sr.human_verified,
        sr.matched_at,
        p.paper_id,
        p.doi            AS candidate_doi,
        p.title          AS candidate_title,
        p.pub_year       AS candidate_year,
        p.is_retracted   AS candidate_is_retracted,
        s.public_id      AS submission_public_id,
        s.created_at     AS submitted_at,
        r.public_id      AS report_public_id,
        -- The latest decision, or NULL when nothing has been decided. A
        -- correlated subquery rather than a join, because a reference may
        -- have several reviews and only the most recent one is its state.
        (SELECT mr.decision
           FROM match_review mr
          WHERE mr.submission_id = sr.submission_id
            AND mr.ref_seq       = sr.ref_seq
          ORDER BY mr.reviewed_at DESC, mr.review_id DESC
          LIMIT 1)       AS latest_decision,
        (SELECT mr.reviewed_at
           FROM match_review mr
          WHERE mr.submission_id = sr.submission_id
            AND mr.ref_seq       = sr.ref_seq
          ORDER BY mr.reviewed_at DESC, mr.review_id DESC
          LIMIT 1)       AS latest_reviewed_at
  FROM  submission_reference sr
  JOIN  paper p            ON p.paper_id      = sr.paper_id
  JOIN  submission s       ON s.submission_id = sr.submission_id
  LEFT JOIN integrity_report r ON r.submission_id = sr.submission_id
 WHERE  sr.paper_id IS NOT NULL
   AND  sr.match_confidence IS NOT NULL
   -- The queue is exactly the band the gate rejects: matched to something,
   -- but not confidently enough to say anything about it.
   AND  sr.match_confidence < 0.820;

-- ----------------------------------------------------------------------------
-- sp_apply_match_review
-- ----------------------------------------------------------------------------
-- Records a decision and applies its consequence, in one transaction.
--
-- WHAT IT DELIBERATELY DOES NOT DO: re-verdict the already-generated report in
-- place. That would mean re-running the waterfall CASE for one item, and that
-- CASE lives in sp_generate_report — which cannot simply be called again,
-- because integrity_report.submission_id is UNIQUE and one submission has
-- exactly one report. The options were to duplicate a thirty-line CASE into a
-- second procedure, or to redefine the graded procedure to share a function.
--
-- Both were rejected for now. A duplicated CASE is the precise shape of a bug
-- already found in this project once: the Python match gate and the SQL CASE
-- disagreed about NOT_APPLICABLE because the same rule existed twice.
-- Redefining sp_generate_report also drops its EXECUTE grant (migration 006),
-- and it is the single most load-bearing routine here.
--
-- So the consequence applied is the honest one: the reference is marked
-- verified or unmatched, and the report is flagged needs_recompute, which the
-- report page already surfaces as "the underlying data changed after this
-- report was built — re-run the check". The user is told their report is
-- stale rather than being shown a verdict silently edited underneath them.
DROP PROCEDURE IF EXISTS sp_apply_match_review;
DELIMITER //
CREATE PROCEDURE sp_apply_match_review(
    IN  p_submission_id BIGINT UNSIGNED,
    IN  p_ref_seq       INT,
    IN  p_decision      VARCHAR(16),
    IN  p_reviewer      BIGINT UNSIGNED,
    IN  p_note          VARCHAR(500),
    OUT p_review_id     BIGINT UNSIGNED
)
BEGIN
    DECLARE v_confidence DECIMAL(4,3);
    DECLARE v_paper_id   BIGINT UNSIGNED;
    DECLARE v_exists     INT DEFAULT 0;

    DECLARE EXIT HANDLER FOR SQLEXCEPTION
    BEGIN
        ROLLBACK;
        RESIGNAL;
    END;

    IF p_decision NOT IN ('CONFIRMED', 'REJECTED') THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'decision must be CONFIRMED or REJECTED';
    END IF;

    SELECT COUNT(*), MAX(match_confidence), MAX(paper_id)
      INTO v_exists, v_confidence, v_paper_id
      FROM submission_reference
     WHERE submission_id = p_submission_id AND ref_seq = p_ref_seq;

    IF v_exists = 0 THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'no such submission reference';
    END IF;

    START TRANSACTION;

      -- The label, snapshotted before anything is changed.
      INSERT INTO match_review
          (submission_id, ref_seq, decision, reviewed_by,
           observed_confidence, paper_id_at_review, note)
      VALUES
          (p_submission_id, p_ref_seq, p_decision, p_reviewer,
           v_confidence, v_paper_id, p_note);

      SET p_review_id = LAST_INSERT_ID();

      IF p_decision = 'CONFIRMED' THEN
          UPDATE submission_reference
             SET human_verified = 1
           WHERE submission_id = p_submission_id AND ref_seq = p_ref_seq;
      ELSE
          -- A rejection says the candidate was the WRONG paper. Clearing
          -- paper_id is what stops it being offered again and what keeps the
          -- reference honestly unmatched; the rejected id survives in
          -- match_review.paper_id_at_review, so the mistake stays measurable.
          UPDATE submission_reference
             SET human_verified = 0,
                 paper_id       = NULL,
                 match_confidence = NULL,
                 match_method   = 'none'
           WHERE submission_id = p_submission_id AND ref_seq = p_ref_seq;
      END IF;

      -- Tell the reader their report predates this decision.
      UPDATE integrity_report
         SET needs_recompute = TRUE
       WHERE submission_id = p_submission_id;

    COMMIT;
END //
DELIMITER ;

-- ----------------------------------------------------------------------------
-- Grants
-- ----------------------------------------------------------------------------
GRANT SELECT, INSERT ON ric.match_review TO 'ric_app';
GRANT SELECT ON ric.v_review_queue TO 'ric_app';
GRANT EXECUTE ON PROCEDURE ric.sp_apply_match_review TO 'ric_app';

-- No UPDATE or DELETE on match_review for the application, deliberately. A
-- review is a historical claim about what someone decided; revisiting it
-- means recording a NEW decision, which INSERT covers. Nothing in the
-- application has a reason to rewrite or erase one, and an append-only table
-- is what makes the error-rate measurement trustworthy.

-- ric_reader is NOT granted v_review_queue. The NL->SQL console runs as
-- ric_reader so that a bug there cannot reach user data, and this view joins
-- submission — which carries user_id — to raw reference text. Migration 004
-- grants that role per-table rather than schema-wide, so the omission is the
-- control.

FLUSH PRIVILEGES;
