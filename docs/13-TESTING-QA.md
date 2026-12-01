# 13 — Testing and Quality Assurance

**Purpose:** how you know the thing works. For this product specifically, "it runs without
errors" and "it produces correct verdicts" are completely different claims, and only the second
one matters.

**The central problem:** you're building a system whose output is a factual claim about the world
("this paper is retracted"). You cannot test that with mocks alone. You need ground truth that a
human verified.

---

## 1. Test pyramid for this project

```
        ╱ Manual / exploratory ╲          ~10 scenarios, before each demo
      ╱   E2E (real APIs)        ╲        ~8 tests, run nightly (they cost credits)
    ╱   Integration (real DBs)     ╲      ~40 tests, run on every push
  ╱   Unit (pure functions)          ╲    ~150 tests, run on save
╱                                      ╲
────────────────────────────────────────
  Ground-truth correctness suite  ← the one that actually matters (§2)
```

The ground-truth suite sits alongside the pyramid rather than inside it, because it answers a
different question: not "does the code do what I wrote" but "is what I wrote correct about
reality".

---

## 2. The ground-truth fixture set (build this before the pipeline)

**This is a human task** (`02` §3). An agent asked for "30 known retracted DOIs" will produce a
mixture of real and invented ones, and you will then calibrate your system against fiction.

### 2.1 Composition — 30+ references, each hand-verified

| Bucket | Count | What it tests |
|--------|-------|---------------|
| Confirmed retracted, DOI present, in RW | 6 | The happy path |
| Confirmed retracted, in RW but **not** flagged in Crossref | 2 | Source disagreement handling |
| Expression of concern (not full retraction) | 3 | `CONCERN` vs `RETRACTED` distinction |
| **Reinstated after retraction** | 1 | The case almost everyone gets wrong |
| Clean, well-known, high-profile | 5 | Must not false-positive |
| Clean, in a UGC-CARE-listed Indian journal | 3 | Your differentiator's positive path |
| Clean paper in a **non**-CARE, non-DOAJ venue | 3 | `VENUE_FLAG` path |
| Clean paper that **cites** ≥1 retracted paper | 3 | `CHAIN_RISK` path |
| No DOI, obscure regional journal | 3 | `UNVERIFIABLE` path — must NOT come back `CLEAN` |
| Deliberately malformed / nonsense reference | 2 | Graceful `UNVERIFIABLE` |
| Preprint + published version of the same work | 1 | Deduplication |

### 2.2 Format

```yaml
# tests/fixtures/ground_truth.yaml
- id: gt_001
  raw_reference: "Kumar R, et al. Efficacy of compound Z. J Appl Biol. 2019;12(3):45-52. doi:10.1234/jab.2019.1122."
  expected_verdict: RETRACTED
  expected_match_method: doi_exact
  expected_min_confidence: 1.0
  verified_by: nishchith
  verified_on: 2026-10-02
  verification_note: "Retraction notice read directly at doi.org/10.1234/jab.2023.0455; RW row confirmed"
  expected_sources:
    retraction_watch: true
    openalex: true
    crossref: false          # known lag — intentional disagreement case
```

The `verified_by` / `verification_note` fields are not bureaucracy. In three months, when a test
fails, the difference between "our code broke" and "the data changed" depends on knowing how the
expectation was established.

### 2.3 Metrics to compute and record

Run the suite and record these in your report — they are also your best viva material:

```
Retraction detection:
  Precision = TP / (TP + FP)      ← false positives are the dangerous direction here
  Recall    = TP / (TP + FN)
Matching:
  Match rate           = matched / total
  False match rate     = wrong paper matched / matched
  Unverifiable rate    = unverifiable / total
Venue checks:
  UGC-CARE match accuracy (hand-checked against the official list)
```

**Target: precision on retraction detection = 1.00.** A false "retracted" accusation against a
real paper is the worst output this system can produce. Bias every threshold toward
`UNVERIFIABLE` over a wrong positive.

**Record the numbers you actually achieve, not the numbers you hoped for.** "Precision 1.00,
recall 0.87, unverifiable rate 12%" is a defensible, honest result and a genuinely good answer
in a viva. "It works" is not.

---

## 3. The hand-built citation graph (for the recursive CTE)

Do not test the CTE against real data first. Build a graph you can compute by hand.

```
        A (submission's reference)
       ╱ │ ╲
      B  C  D                      depth 1:  B, C, D        — C is RETRACTED
     ╱     ╲
    E       F                      depth 2:  E, F           — F is RETRACTED
   ╱ ╲       ╲
  G   H       B  ← cycle back      depth 3:  G, H           — G is RETRACTED
                                   (B already seen at depth 1 → counted at depth 1 only)

Hand-computed expectations for A:
  retracted_d1 = 1 (C)      total_d1 = 3
  retracted_d2 = 1 (F)      total_d2 = 2
  retracted_d3 = 1 (G)      total_d3 = 2
  chain_risk = 1.00(1) + 0.40(1) + 0.15(1) = 1.55
```

This fixture tests, in one go: depth counting, the shallowest-depth dedup rule, and cycle safety.
Write it as a SQL seed file and assert the exact numbers.

**If this test passes, you understand your own query. If you can't write this fixture, you don't
yet — and the viva will find out.**

---

## 4. Unit tests (fast, no I/O)

| Module | What to test |
|--------|--------------|
| DOI extraction | Trailing `.`/`,`/`)`; `https://doi.org/` prefix; uppercase; multiple DOIs in one string; DOI inside a URL; no DOI |
| DOI normalisation | Case folding, prefix stripping, whitespace — **all inputs that should map to the same key actually do** |
| Reference splitting | Numbered `[1]`; numbered `1.`; author-year; hanging indents; hyphenated line breaks; a references section followed by an appendix |
| Confidence scoring | Known title/author/year combinations → expected score; boundary at the threshold |
| Verdict resolution | Every combination of the three sources → correct verdict; severity ordering; `UNVERIFIABLE` never becoming `CLEAN` |
| Risk scoring | Known inputs → hand-computed outputs; bands at boundaries |
| Pruning predicate | Each condition triggers independently; a clean recent paper still expands (recency rule) |
| NL→SQL builder | Allowlisted fields map correctly; **injection attempts are parameterised**; unrecognised terms reported not guessed; LIMIT always appended |
| Rate-limit key function | Authenticated → user key; anonymous → hashed IP+session |

**Property-based tests worth having** (`hypothesis`): for any string, DOI extraction never
raises; for any two references, confidence is symmetric where it should be; normalisation is
idempotent (`normalise(normalise(x)) == normalise(x)`).

---

## 5. Integration tests (real MySQL, MongoDB, Redis via Docker Compose; mocked HTTP)

| Area | Tests |
|------|-------|
| Migrations | Run clean on empty DB; run on existing DB; `schema_migrations` correct |
| RW ingest | Loads N rows; **re-running produces no duplicates**; `Reinstatement` flips `is_retracted` back |
| `sp_generate_report` | Produces items; **forced failure mid-procedure → full rollback, no partial report** |
| `trg_after_insert_retraction` | Flips the paper flag; marks affected reports stale; writes audit row |
| `trg_before_insert_report_item` | Rejects `CLEAN` with NULL confidence |
| `v_user_reports` | User A cannot see user B's rows |
| Recursive CTE | The §3 fixture, exact numbers |
| GRANT/REVOKE | `ric_web` connection cannot `DROP`; `ric_reader` cannot `INSERT` |
| Job resumption | Kill a worker mid-job; restart; job resumes from its recorded stage, no duplicate rows |
| Idempotency | Enqueue the same submission twice → one report |
| Cascade delete | Delete account → MySQL rows, Mongo docs, files all gone |

**The rollback test is the one to demo live.** Force an error inside `sp_generate_report` and
show that no report row exists afterwards.

---

## 6. End-to-end tests (real upstream APIs — run nightly, not per-push)

These cost credits, so run them on a schedule and keep them few.

| Test | Asserts |
|------|---------|
| Known retracted DOI, live waterfall | Verdict `RETRACTED`; all three source answers recorded |
| Known clean DOI | `CLEAN`; no false positive |
| Batch fetch of 50 works | One list query; credits consumed as expected |
| Full submission, depth 2 | Completes; report produced; credits within expected range |
| Rate limiter behaviour | 100 rapid requests produce **zero upstream 429s** |
| Credit guard | Simulate 95% consumption → new deep scans refused, depth-2 still served |
| Upstream outage | Mock a 503 from OpenAlex → job goes `DEFERRED`, not `FAILED`; local checks still work |

**Assert on credits consumed.** A regression that turns your batch fetch back into a loop of
singletons is invisible functionally and catastrophic to your budget. That's exactly the kind of
change an agent makes while "simplifying" code.

---

## 7. Security tests (from `12` §11, automated where possible)

| Test | Method |
|------|--------|
| SQL injection via NL console | Parameterised payload set; assert no schema change and no error leak |
| XSS via reference text | Submit `<script>` payloads; assert escaped output |
| IDOR | User A requests user B's report → 404 |
| Renamed executable upload | `.exe` renamed `.pdf` → rejected at magic-byte check |
| Path traversal filename | `../../etc/passwd` → no effect |
| Oversized upload | Rejected at the edge |
| Zip/PDF bomb | Extraction times out; worker survives |
| Missing secret | App refuses to start |
| Header check | All `12` §8 headers present |

Run these in CI. Security tests that only run when someone remembers don't run.

---

## 8. Performance tests

| Test | Target |
|------|--------|
| Recursive CTE, 100k citation rows, depth 2 | < 200 ms |
| Recursive CTE, depth 3 | < 1 s |
| Report page load (cached) | < 500 ms |
| Report page load (cold) | < 1.5 s |
| Full submission, 40 refs, depth 2, warm cache | < 45 s p50 |
| PDF export, 40 refs | < 5 s |
| 20 concurrent submissions | No timeouts; queue absorbs the spike |

**Capture `EXPLAIN` output before and after adding `idx_citation_cited`** and put both in your
report (`05` §5). A measured before/after is worth more than any assertion about indexing.

---

## 9. What not to test (avoid wasting effort)

- Third-party library internals
- That Flask routes exist (a smoke test covers it)
- Generated HTML structure in detail — brittle, breaks on every CSS change
- Exact wording of user-facing copy — it will change
- Upstream API *contents* (that a specific paper has 38 references — data changes)

Test **your** logic, and test **your** contract with upstreams (shapes, error handling, credit
accounting), not their data.

---

## 10. CI pipeline

```
on: push
  1. Lint (ruff) + format check (black)
  2. Secret scan (gitleaks)
  3. Unit tests
  4. Integration tests (Docker Compose services)
  5. Security test subset
  6. pip-audit
on: schedule (nightly)
  7. E2E tests against live APIs
  8. Ground-truth correctness suite → publish precision/recall to a tracked file
```

**Track the ground-truth metrics over time in a committed file.** If recall drops from 0.90 to
0.74 after a refactor, you want that visible in a diff, not discovered during your viva.

---

## 11. Manual test script (run before every demo and before deploying)

```
□ Paste 5 references including one known retracted   → correct verdicts
□ Upload a clean PDF                                 → extraction works
□ Upload a scanned PDF                               → graceful failure + paste fallback
□ Upload a .exe renamed .pdf                         → rejected
□ Run a deep scan                                    → completes or defers honestly
□ Open the chain visualisation                       → renders, matches the numbers on the card
□ Run an NL query                                    → SQL + parameters shown separately
□ Insert a retraction via SQL for a paper in an existing report
                                                     → report flagged stale, audit row written
□ Force an error inside sp_generate_report            → rollback, no partial report
□ Connect as ric_web and try DROP TABLE paper        → denied
□ Log in as user A, request user B's report          → 404
□ Delete account                                     → all data gone across MySQL + Mongo + disk
□ Check a report on a phone                          → readable, no horizontal scroll
□ Tab through the report                             → focus visible, order sensible
□ Set OS reduced-motion                              → animations static
```

The last six lines are the ones teams skip and examiners check.
