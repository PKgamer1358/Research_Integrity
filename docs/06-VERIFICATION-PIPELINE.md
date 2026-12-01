# 06 — Verification Pipeline Specification

**Purpose:** the exact logic that turns a reference string into a verdict. This is the
intellectual core of the product. Everything else is plumbing around it.

---

## 1. Verdict states (the six-state model)

The most important design decision in this product is refusing to collapse "we don't know"
into "it's fine".

| Verdict | Meaning | Colour | Shown as |
|---------|---------|--------|----------|
| `RETRACTED` | Confirmed retraction or withdrawal from ≥1 authoritative source | Red | "Retracted — do not cite" |
| `CONCERN` | Expression of concern, or a correction that affects findings | Orange | "Under concern — verify before citing" |
| `VENUE_FLAG` | Paper itself not retracted, but venue is predatory / not on UGC-CARE / not in DOAJ | Yellow | "Venue credibility concern" |
| `CHAIN_RISK` | Paper is clean, but its own citation chain contains retracted work | Purple | "Cites retracted work (N at depth D)" |
| `CLEAN` | Matched with high confidence; all sources agree it is not retracted; venue is listed | Green | "No issues found" |
| `UNVERIFIABLE` | Could not resolve to a known paper, or match confidence below threshold | Grey | "Could not verify — manual check needed" |

### Rules that must never be violated

1. **`CLEAN` requires a confident match.** No match, low confidence, or no DOI and no confident
   title match → `UNVERIFIABLE`. Never `CLEAN`.
2. **`CLEAN` requires positive confirmation, not absence of evidence.** "Not in the retraction
   database" is only meaningful if the paper *is* in the bibliographic database. A paper nobody
   has heard of is `UNVERIFIABLE`.
3. **Verdicts can stack.** A paper can be `VENUE_FLAG` *and* `CHAIN_RISK`. Store the primary
   verdict by severity (the table order above is the severity order) and keep all applicable
   flags in `details_json`. Show all of them in the UI.
4. **Severity ordering for the primary verdict:**
   `RETRACTED > CONCERN > VENUE_FLAG > CHAIN_RISK > UNVERIFIABLE > CLEAN`.
   Note `UNVERIFIABLE` outranks `CLEAN` — when in doubt, do not reassure.

---

## 2. The retraction waterfall

Run all three sources for every matched reference. Do **not** stop at the first hit — you want
disagreement data, and disagreement is a feature.

```
INPUT: paper_id (already matched), doi

STEP 1 — LOCAL MIRROR (authoritative, 0 credits, ~1 ms)
  SELECT from retraction WHERE paper_id = ?
  · Row with nature IN ('Retraction','Expression of concern') → positive
  · Row with nature = 'Reinstatement' more recent than the retraction → NOT retracted
  · No row → negative (but continue; the mirror may lag for very recent retractions)

STEP 2 — OPENALEX (1 credit singleton, or free if batched)
  GET /works/doi:{doi}  →  is_retracted
  · Prefer to have this already from the batch fetch during matching

STEP 3 — CROSSREF (free, polite pool)
  GET /works/{doi}  →  inspect update-to[] for type == 'retraction'
  · Also captures publisher-deposited retractions that may predate RW indexing

RESOLUTION
  · Any source positive → verdict RETRACTED (or CONCERN if the only signal is an EoC)
  · All three negative AND the paper was found in ≥1 bibliographic source → CLEAN-eligible
  · Paper not found anywhere → UNVERIFIABLE
  · Sources DISAGREE → verdict RETRACTED (fail safe) + disagreement recorded in details_json
    and surfaced in the UI as "sources disagree — see detail"
```

### Why run all three when one would do

- **Sync lag is real and asymmetric.** RW indexes some retractions before Crossref; publishers
  deposit others to Crossref before RW picks them up; OpenAlex derives from both and lags both.
- **Showing the disagreement is your credibility feature.** Competitors present a single
  boolean. "Retraction Watch says retracted; Crossref has no retraction notice" is more useful
  to a researcher than a bare red flag, and it's honest about the state of the world.
- It costs nearly nothing: step 1 is local, step 2 is already fetched, step 3 is free.

Record per-source answers in `details_json`:
```json
{
  "sources": {
    "retraction_watch": {"retracted": true,  "nature": "Retraction",
                         "date": "2023-04-11", "reason": "Concerns about data"},
    "openalex":         {"retracted": true,  "checked_at": "2026-09-28T10:00:00Z"},
    "crossref":         {"retracted": false, "update_to": []}
  },
  "disagreement": true,
  "mirror_age_days": 1
}
```

---

## 3. Matching: reference string → paper

### 3.1 The cascade

| Order | Method | `match_method` | Confidence | Cost |
|-------|--------|---------------|------------|------|
| 1 | DOI found in the reference text by regex, resolves in OpenAlex/Crossref | `doi_exact` | 1.00 | ~0 |
| 2 | Crossref `query.bibliographic` returns a match whose title similarity ≥ 0.90 and year matches ±1 | `crossref_biblio` | 0.75–0.95 | list query |
| 3 | Semantic Scholar title search, verified by author overlap | `s2_title` | 0.60–0.85 | 1 req/s |
| 4 | Local FULLTEXT search + `rapidfuzz` verification against papers already in our DB | `fuzzy_title` | 0.50–0.85 | ~0 |
| — | Nothing above threshold | `none` | — | — |

**DOI regex:** `10\.\d{4,9}/[-._;()/:a-zA-Z0-9]+` — then strip trailing punctuation
(`.`, `,`, `)`) that reference formatting commonly glues on. This single detail causes a
surprising share of failed lookups; handle it explicitly and test it.

### 3.2 Confidence scoring

```
confidence = 0.55 × title_similarity          (rapidfuzz token_set_ratio, normalised 0–1)
           + 0.25 × author_overlap            (Jaccard on normalised surnames)
           + 0.20 × year_proximity            (1.0 exact, 0.5 within 1 yr, 0 otherwise)

DOI exact match bypasses this entirely → confidence = 1.00
```

**Threshold: 0.82.** Below that → `UNVERIFIABLE`, and the item goes to the low-confidence
review queue.

This number is a **judgement call you own** (see `02` §2). Tune it against your ground-truth
set (`13` §2) and record the chosen value plus its measured false-positive/false-negative rate
in `DECISIONS.md`. Being able to say "at 0.82 we get 4% false matches and 9% unnecessary
unverifiables, and we chose to bias toward unverifiable" is a strong viva answer.

### 3.3 Traps that will bite you

| Trap | Why it happens | Mitigation |
|------|---------------|------------|
| Trailing punctuation on DOIs | Reference styles append `.` or `,` | Strip after regex |
| DOI in the text belongs to the *retraction notice*, not the paper | Some styles cite the notice | Check Crossref `type`; a notice has `update-to` pointing at the original |
| Same title, different papers | Conference version vs journal version | Year + author + venue disambiguation |
| Preprint vs published version | Different DOIs, same work | OpenAlex groups these; prefer the published version but flag if either is retracted |
| Non-Latin / transliterated author names | Normalisation differences | Normalise to ASCII fold; lower the author weight rather than rejecting |
| References spanning multiple lines / hyphenated across line breaks | PDF text extraction artefact | De-hyphenate and join before splitting into entries |
| "et al." collapsing the author list | Style convention | Only compare the first author when the list is truncated |
| Ibid. / op. cit. back-references | Humanities styles | Detect and resolve against the previous entry, or mark `UNVERIFIABLE` |

---

## 4. Citation-chain traversal

### 4.1 Algorithm

```
visited        = set()
frontier       = [depth-1 nodes]   # the user's own references
nodes_budget   = MAX_NODES_PER_JOB (5000)

for depth in 1..max_depth:
    # 1. what do we already have locally?
    local  = SELECT cited_paper_id FROM citation WHERE citing_paper_id IN frontier
             (for nodes where refs_fetched_at IS NOT NULL — costs 0 credits)

    # 2. which frontier nodes still need fetching?
    to_fetch = [n for n in frontier if n.refs_fetched_at IS NULL]

    # 3. PRUNE before spending anything (only applies to depth 2→3)
    if depth == 3:
        to_fetch = [n for n in to_fetch if is_suspicious(n)]

    # 4. batch fetch, 50 IDs per OpenAlex list query
    for batch in chunks(to_fetch, 50):
        check_credit_guard()            # abort to DEFERRED if exhausted
        works = openalex.get_works_batch(batch)
        persist papers + citation edges
        mark refs_fetched_at = NOW()

    # 5. advance
    next_frontier = (local ∪ fetched) − visited
    visited |= next_frontier
    if len(visited) > nodes_budget: mark PARTIAL and stop
    frontier = next_frontier
```

### 4.2 The pruning predicate (`is_suspicious`)

```
is_suspicious(node) =
      node.is_retracted
   OR node.venue not in (UGC-CARE ∪ DOAJ)
   OR node.retracted_ref_count_d1 > 0        # denormalised, already known
   OR node.pub_year >= (current_year - 3)    # recent work: retractions cluster in recent years
```

**Defend it like this:** Candal-Pedreira et al. (2024) found that paper-mill retractions cluster
— such papers cite and are cited by others retracted for the same reason. Risk is therefore
concentrated, not uniform. Expanding clean nodes with clean neighbourhoods into depth 3 spends
the entire API budget to find nothing. Pruning toward the signal is cheaper *and* better matched
to the empirical finding the project is built on.

This is also, frankly, a better novelty claim than brute-force depth-3 expansion: it's an
*algorithm* derived from a published finding, not just a bigger loop.

### 4.3 Chain risk scoring

```
chain_risk(reference) =
      1.00 × retracted_at_depth_1
    + 0.40 × retracted_at_depth_2
    + 0.15 × retracted_at_depth_3

normalised_chain_risk = min(1.0, chain_risk / 3.0)
```

**Weight rationale (have this ready):** a retraction in the user's own bibliography is a direct
problem they must fix. A retraction one hop away weakens a source they rely on — relevant but
indirect. Two hops away is weak evidence, included because paper-mill clusters show up there,
but deliberately down-weighted so it can't dominate the score. The 1.0 / 0.4 / 0.15 ratios are
roughly geometric, reflecting that evidential relevance decays with distance.

Record these in `DECISIONS.md`. If asked "why not 0.5 and 0.25", the honest answer — "we chose
a geometric decay and calibrated against our 30-paper ground-truth set so that known-clean
reviews score below 20" — is a good answer. "It seemed right" is not.

---

## 5. Overall report risk score

```
report_risk (0–100) =
    45 × (retracted_direct_count / total_references)
  + 20 × (concern_count          / total_references)
  + 15 × (venue_flagged_count    / total_references)
  + 15 × mean(normalised_chain_risk across references)
  +  5 × (unverifiable_count     / total_references)

Bands:  0–15 Low  ·  16–40 Moderate  ·  41–70 High  ·  71–100 Critical
```

**Why `unverifiable` carries weight at all:** a bibliography where a third of entries can't be
resolved is genuinely lower-confidence work, even if nothing is provably retracted. But it's
weighted lowest because it may reflect our coverage gaps rather than the author's error — and
the UI must say so explicitly rather than implying the author did something wrong.

**Always show the breakdown, never just the number.** A single opaque score is exactly the kind
of thing researchers distrust, and rightly.

---

## 6. Data-freshness handling

Every report carries the age of the underlying data:

```
report.data_as_of = {
  retraction_watch_pulled_at: <timestamp>,
  ugc_care_list_updated_at:   <date>,
  doaj_mirror_updated_at:     <date>
}
```

| Condition | Behaviour |
|-----------|-----------|
| RW mirror < 2 days old | Normal |
| RW mirror 2–7 days old | Show age in the report footer |
| RW mirror > 7 days old | **Amber banner** on the report: "Retraction data is N days old" |
| UGC-CARE list > 90 days old | Amber banner on venue verdicts specifically |

A tool that quietly serves stale retraction data is worse than no tool, because the user
believes they've checked. Surfacing staleness costs you a banner and buys you the right to be
trusted.

---

## 7. Re-check on new information

When the daily RW ingest inserts a retraction that affects an existing report,
`trg_after_insert_retraction` sets `needs_recompute = TRUE` (see `05` §8.1). Then:

1. A scheduled job picks up flagged reports and calls `sp_recompute_report_risk`.
2. The report's history is preserved — store the new score alongside the old with a timestamp,
   don't overwrite. Users should be able to see that a report changed and why.
3. If the report owner opted in, send an email: "A paper you cited in <report> has since been
   retracted."

This closes the loop that every competitor leaves open, and it's a feature a real user would
actually value: the check doesn't expire the moment you close the tab.

---

## 8. Worked example (use this as your demo script)

```
Input reference:
  "Smith J, Doe A. Novel biomarker for X. J Predatory Sci. 2019;4(2):100-110.
   doi:10.1234/jps.2019.0042."

Stage 1 EXTRACT   → one reference string isolated
Stage 2 MATCH     → DOI regex hit: 10.1234/jps.2019.0042 (trailing '.' stripped)
                  → resolves in OpenAlex → paper_id 8812, confidence 1.00, method doi_exact
Stage 3 CHECK     → local RW mirror: no row
                  → OpenAlex: is_retracted = false
                  → Crossref: no update-to
                  → venue "J Predatory Sci": not in UGC-CARE, not in DOAJ → VENUE_FLAG
Stage 4 TRAVERSE  → 38 depth-1 refs fetched (1 batch, 10 credits)
                  → 3 of them retracted
                  → node is suspicious (venue flag) → expand to depth 3
                  → 2 more retracted at depth 3
Stage 5 SCORE     → chain_risk = 1.00×3 + 0.40×0 + 0.15×2 = 3.30 → normalised 1.00
                  → primary verdict: VENUE_FLAG (severity) + CHAIN_RISK flag
Output card:
  🟡 Venue credibility concern · ⚫ Cites 3 retracted papers directly, 2 more at depth 3
  "This paper is not retracted, but it was published in a venue not listed in UGC-CARE
   or DOAJ, and it relies on 3 retracted papers in its own bibliography."
```

That final sentence — plain language, specific numbers, no jargon — is the actual product.
Everything in these documents exists to make that one sentence trustworthy.
