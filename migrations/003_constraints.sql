-- ============================================================================
-- 003_constraints.sql
-- ============================================================================
-- Closes range-constraint gaps found while testing migration 002.
--
-- HOW THESE WERE FOUND, because the story is worth telling in the report:
-- the forced-rollback test for sp_generate_report passed max_depth = 9 expecting
-- a CHECK violation, and nothing failed. Investigation showed
-- submission.requested_depth carries chk_submission_depth (BETWEEN 1 AND 3) but
-- its sibling column integrity_report.max_depth_used carried no constraint at
-- all. One table validated the depth, the other accepted anything a TINYINT could
-- hold. An audit of every other count column found the same class of gap.
--
-- All five constraints were verified against the live data before being added
-- (zero violating rows across 69,779 papers and 72,399 notices), so the ALTERs
-- apply cleanly rather than failing on historical data.
--
-- NOTE ON RE-RUNNABILITY: MySQL has no ADD CONSTRAINT IF NOT EXISTS, so unlike
-- 001 and 002 this migration is not self-idempotent. The runner records a
-- migration only on full success, which guarantees once-only execution in the
-- normal case; a partial failure here needs the already-applied constraints
-- dropped by hand before retrying.
-- ============================================================================


-- ----------------------------------------------------------------------------
-- Traversal depth must be 1-3, matching chk_submission_depth on the submission
-- table. DEEP_SCAN_MAX_DEPTH is 3 (DECISIONS.md A1b); there is no depth 4.
--
-- Beyond closing the inconsistency, this constraint is what makes the forced
-- failure in sp_generate_report's rollback demo possible: passing max_depth = 9
-- now fails on the first INSERT inside the transaction, which is exactly the
-- controlled error the EXIT HANDLER + ROLLBACK + RESIGNAL path needs in order to
-- be demonstrated.
-- ----------------------------------------------------------------------------
ALTER TABLE integrity_report
  ADD CONSTRAINT chk_report_max_depth CHECK (max_depth_used BETWEEN 1 AND 3);


-- ----------------------------------------------------------------------------
-- Node and reference counts cannot be negative. These are populated by
-- aggregate queries, and a negative value would mean the aggregation itself is
-- broken — better to fail loudly at write time than to render a nonsensical
-- report.
-- ----------------------------------------------------------------------------
ALTER TABLE integrity_report
  ADD CONSTRAINT chk_report_nodes_visited CHECK (nodes_visited >= 0);

ALTER TABLE submission
  ADD CONSTRAINT chk_submission_ref_count CHECK (reference_count >= 0);

ALTER TABLE paper
  ADD CONSTRAINT chk_paper_retracted_ref_count CHECK (retracted_ref_count_d1 >= 0);


-- ----------------------------------------------------------------------------
-- Chain counts: non-negative, and the retracted count at each depth can never
-- exceed the total at that depth. The second half is the more interesting
-- guarantee — it encodes the invariant that retracted nodes are a SUBSET of
-- visited nodes, so a bug in the recursive CTE that counted retractions without
-- counting totals would be caught at write time rather than surfacing as a
-- report claiming 5 retracted references out of 3.
-- ----------------------------------------------------------------------------
ALTER TABLE report_item
  ADD CONSTRAINT chk_item_chain_non_negative CHECK (
        chain_retracted_d1 >= 0 AND chain_retracted_d2 >= 0
    AND chain_retracted_d3 >= 0 AND chain_total_d1 >= 0
    AND chain_total_d2 >= 0 AND chain_total_d3 >= 0
  );

ALTER TABLE report_item
  ADD CONSTRAINT chk_item_retracted_within_total CHECK (
        chain_retracted_d1 <= chain_total_d1
    AND chain_retracted_d2 <= chain_total_d2
    AND chain_retracted_d3 <= chain_total_d3
  );
