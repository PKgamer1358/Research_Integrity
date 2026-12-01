-- ============================================================================
-- tests/fixtures/eight_node_graph.sql
-- ============================================================================
-- The hand-built citation graph from docs/13-TESTING-QA.md §3.
--
-- PURPOSE: prove the recursive CTE is correct against numbers computed BY HAND,
-- before ever pointing it at real data. docs/13 §3 puts it bluntly: "If this test
-- passes, you understand your own query. If you can't write this fixture, you
-- don't yet — and the viva will find out."
--
-- Run this in MySQL Workbench during the viva, then run the CTE against node A
-- and show the output matching the hand-computed table below.
--
-- Idempotent: every row is keyed on a 10.9999/fixture.* DOI and re-inserting is
-- a no-op. Tear down with the DELETE at the bottom.
--
-- ----------------------------------------------------------------------------
-- THE GRAPH
-- ----------------------------------------------------------------------------
--
--            A                        <- the submission's reference (depth 0)
--          / | \
--         B  C  D                     depth 1   C is RETRACTED
--        /    \
--       E      F                      depth 2   F is RETRACTED
--      / \      \
--     G   H      B  <- cycle back     depth 3   G is RETRACTED
--
-- EDGES (8 nodes, 8 edges):
--     A -> B      A -> C      A -> D
--     B -> E      C -> F
--     E -> G      E -> H      F -> B   <- the cycle
--
-- RETRACTED NODES: C, F, G
--
-- ----------------------------------------------------------------------------
-- HAND-COMPUTED EXPECTATIONS FOR NODE A AT max_depth = 3
-- ----------------------------------------------------------------------------
--
--   depth 1: {B, C, D}      total_d1 = 3    retracted_d1 = 1   (C)
--   depth 2: {E, F}         total_d2 = 2    retracted_d2 = 1   (F)
--   depth 3: {G, H}         total_d3 = 2    retracted_d3 = 1   (G)
--
--   chain_risk_raw = 1.00(1) + 0.40(1) + 0.15(1) = 1.55
--
-- WHY total_d3 IS 2 AND NOT 3 -- the point of the whole fixture:
--   B is reachable twice: directly from A at depth 1, and again via
--   A -> C -> F -> B at depth 3. The MIN(depth) dedup counts it ONCE, at its
--   SHALLOWEST depth. So B belongs to depth 1 and is absent from depth 3.
--   Without that dedup, total_d1 + total_d3 would double-count B and the risk
--   score would inflate.
--
-- WHY THE RECURSION TERMINATES:
--   F -> B is a genuine cycle. B is reached at depth 3, and because the
--   recursive step's guard is `depth < max_depth` (3 < 3 is false), B is never
--   expanded again. The depth bound IS the cycle protection.
--
-- THIS FIXTURE TESTS THREE THINGS AT ONCE:
--   1. per-depth counting
--   2. the shallowest-depth dedup rule
--   3. cycle safety
-- ============================================================================


-- ----------------------------------------------------------------------------
-- 1. Nodes
-- ----------------------------------------------------------------------------
INSERT INTO paper (doi, title, pub_year, is_retracted) VALUES
  ('10.9999/fixture.a', 'FIXTURE A - the submitted reference', 2024, FALSE),
  ('10.9999/fixture.b', 'FIXTURE B - depth 1, clean',          2023, FALSE),
  ('10.9999/fixture.c', 'FIXTURE C - depth 1, RETRACTED',       2022, TRUE),
  ('10.9999/fixture.d', 'FIXTURE D - depth 1, clean leaf',      2022, FALSE),
  ('10.9999/fixture.e', 'FIXTURE E - depth 2, clean',           2021, FALSE),
  ('10.9999/fixture.f', 'FIXTURE F - depth 2, RETRACTED',       2021, TRUE),
  ('10.9999/fixture.g', 'FIXTURE G - depth 3, RETRACTED',       2020, TRUE),
  ('10.9999/fixture.h', 'FIXTURE H - depth 3, clean',           2020, FALSE)
ON DUPLICATE KEY UPDATE
  title        = VALUES(title),
  pub_year     = VALUES(pub_year),
  is_retracted = VALUES(is_retracted);


-- ----------------------------------------------------------------------------
-- 2. Edges
-- ----------------------------------------------------------------------------
-- Resolved by DOI rather than hardcoded ids, so this file is portable across
-- databases and safe to run against one that already holds real data.
INSERT INTO citation (citing_paper_id, cited_paper_id, source)
SELECT citing.paper_id, cited.paper_id, 'openalex'
FROM (
          SELECT '10.9999/fixture.a' AS citing_doi, '10.9999/fixture.b' AS cited_doi
    UNION SELECT '10.9999/fixture.a',               '10.9999/fixture.c'
    UNION SELECT '10.9999/fixture.a',               '10.9999/fixture.d'
    UNION SELECT '10.9999/fixture.b',               '10.9999/fixture.e'
    UNION SELECT '10.9999/fixture.c',               '10.9999/fixture.f'
    UNION SELECT '10.9999/fixture.e',               '10.9999/fixture.g'
    UNION SELECT '10.9999/fixture.e',               '10.9999/fixture.h'
    UNION SELECT '10.9999/fixture.f',               '10.9999/fixture.b'
) AS edges
JOIN paper citing ON citing.doi = edges.citing_doi
JOIN paper cited  ON cited.doi  = edges.cited_doi
ON DUPLICATE KEY UPDATE source = VALUES(source);


-- ============================================================================
-- VERIFICATION QUERY -- run this and compare against the table above
-- ============================================================================
-- Expected output, exactly:
--
--   retracted_d1 | retracted_d2 | retracted_d3 | total_d1 | total_d2 | total_d3
--   -------------+--------------+--------------+----------+----------+---------
--              1 |            1 |            1 |        3 |        2 |        2
--
-- SET SESSION cte_max_recursion_depth = 64;
--
-- WITH RECURSIVE chain AS (
--     SELECT  p.paper_id, p.is_retracted, 0 AS depth
--     FROM    paper p
--     WHERE   p.doi = '10.9999/fixture.a'
--     UNION ALL
--     SELECT  c.cited_paper_id, cited.is_retracted, ch.depth + 1
--     FROM    chain ch
--     JOIN    citation c     ON c.citing_paper_id = ch.paper_id
--     JOIN    paper    cited ON cited.paper_id    = c.cited_paper_id
--     WHERE   ch.depth < 3
-- ),
-- deduped AS (
--     SELECT   paper_id, MIN(depth) AS depth, MAX(is_retracted) AS is_retracted
--     FROM     chain
--     WHERE    depth > 0
--     GROUP BY paper_id
-- )
-- SELECT
--     COALESCE(SUM(depth = 1 AND is_retracted), 0) AS retracted_d1,
--     COALESCE(SUM(depth = 2 AND is_retracted), 0) AS retracted_d2,
--     COALESCE(SUM(depth = 3 AND is_retracted), 0) AS retracted_d3,
--     COALESCE(SUM(depth = 1), 0) AS total_d1,
--     COALESCE(SUM(depth = 2), 0) AS total_d2,
--     COALESCE(SUM(depth = 3), 0) AS total_d3
-- FROM deduped;


-- ============================================================================
-- SHOW THE DEDUP HAPPENING -- good viva material
-- ============================================================================
-- This query exposes B appearing at BOTH depth 1 and depth 3 before dedup.
-- Run it to make the MIN(depth) rule visible rather than asserted.
--
-- WITH RECURSIVE chain AS (
--     SELECT  p.paper_id, p.title, 0 AS depth
--     FROM    paper p WHERE p.doi = '10.9999/fixture.a'
--     UNION ALL
--     SELECT  c.cited_paper_id, cited.title, ch.depth + 1
--     FROM    chain ch
--     JOIN    citation c     ON c.citing_paper_id = ch.paper_id
--     JOIN    paper    cited ON cited.paper_id    = c.cited_paper_id
--     WHERE   ch.depth < 3
-- )
-- SELECT title, depth FROM chain WHERE depth > 0 ORDER BY title, depth;
--
-- Expect FIXTURE B to appear on TWO rows (depth 1 and depth 3). Then show that
-- the deduped CTE above counts it only at depth 1.


-- ============================================================================
-- TEARDOWN
-- ============================================================================
-- Citation edges go first via ON DELETE CASCADE on paper, so deleting the papers
-- is sufficient.
--
-- DELETE FROM paper WHERE doi LIKE '10.9999/fixture.%';
