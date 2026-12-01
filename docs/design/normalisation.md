# Normalisation — FD Lists and UNF → 3NF Derivation

**Schema under analysis:** `migrations/001_init.sql`
**Date:** 2026-10-02
**Status:** DRAFT — Nishchith must work through §3 and §5 by hand before the viva.

> **"It looks normalised" is not an answer.** The examiner asks you to *prove* it.
> This document is the proof. Read §2 for notation, then work through §3 (the
> headline case) and §5 (the core tables) until you can reproduce the derivation
> on paper without looking.

---

## 1. What the examiner actually asks, and the shape of a good answer

Three questions, near-certain to come up:

| Question | What a good answer contains |
|----------|----------------------------|
| "Is this in 3NF? Prove it." | State the candidate key. List the FDs. Show every non-key attribute depends on the *whole* key and *nothing but* the key. |
| "Show me a 1NF violation you fixed." | §3 — the `Reason` field, with real measured numbers. |
| "Isn't that column redundant?" | §7 — yes, deliberately, and here is the trigger that keeps it consistent. |

The weakest possible answer is pointing at a diagram. The strongest is writing the
FDs out and walking the decomposition.

---

## 2. Notation

```
X → Y        X functionally determines Y
             (for any two rows with the same X, their Y must be equal)

{A, B} → C   the COMBINATION of A and B determines C

CK           candidate key — a minimal attribute set that determines every
             other attribute

PK           the candidate key chosen as primary

partial      a non-key attribute depending on PART of a composite key
dependency   -> violates 2NF

transitive   a non-key attribute depending on another NON-KEY attribute
dependency   -> violates 3NF
```

**Normal form definitions used throughout:**

- **1NF** — every attribute holds a single atomic value; no repeating groups.
- **2NF** — 1NF, and no non-key attribute depends on only part of a composite key.
- **3NF** — 2NF, and no non-key attribute depends transitively on the key via
  another non-key attribute.

**A shortcut worth stating in the viva:** a table whose only candidate key is a
single surrogate attribute is *trivially* in 2NF — there is no composite key, so a
partial dependency is impossible. That makes the interesting proofs the ones with
composite keys (`citation`, `authorship`, `affiliation`, `retraction_reason`,
`report_item`) and the ones where a transitive dependency could lurk (`paper`).

---

## 3. The headline case — `Reason` is a 1NF violation, with real numbers

This is the derivation to lead with, because it is driven by measured data rather
than a contrived textbook example.

### 3.1 What the upstream data actually contains

From `docs/design/data-inspection.md` §4, measured over all 72,831 Retraction
Watch records:

| Measure | Value |
|---------|-------|
| Distinct reason values in the corpus | **112** (a controlled vocabulary) |
| Reasons per record — minimum | 1 |
| Reasons per record — most common | 3 (16,057 records) |
| Reasons per record — **maximum** | **17** |

A single cell looks like this:

```
Author Unresponsive;Compromised Peer Review;Error by Journal/Publisher;
Investigation by Journal/Publisher;Investigation by Third Party;Rogue Editor;
Upgrade/Update of Prior Notice(s);
```

### 3.2 UNF — the naive design (and what `docs/05` §4's DDL sketch proposed)

```
retraction_unf(
    rw_record_id,
    paper_doi,
    paper_title,
    journal_name,
    journal_publisher,
    nature,
    reason,              <-- "A;B;C;..." up to 17 values
    retraction_date,
    notice_doi,
    paywalled,
    notes
)
```

**Four distinct problems:**

1. `reason` is a **repeating group** packed into one cell → violates **1NF**.
2. `paper_title` depends on the paper, not on the retraction notice.
3. `journal_name` depends on the paper's venue, not on the retraction.
4. `journal_publisher` depends on `journal_name`, not on the key at all →
   **transitive**.

### 3.3 Step 1: UNF → 1NF (make `reason` atomic)

The repeating group must become rows. Two candidate decompositions:

**Option A — one row per (retraction, reason) in the retraction table itself:**

```
retraction_1nf(rw_record_id, reason, nature, retraction_date, ...)
    CK = {rw_record_id, reason}
```

This achieves 1NF but is poor: `nature`, `retraction_date`, `notice_doi` and
`notes` would all repeat across every reason row for the same notice — up to 17
times. That is a partial dependency on `rw_record_id` alone, which immediately
violates 2NF.

**Option B — separate the vocabulary and the association (chosen):**

```
reason_vocabulary(reason_id, reason_text)
    FDs:  reason_id   → reason_text
          reason_text → reason_id        [reason_text is also a CK]
    CK  = {reason_id}, {reason_text}

retraction_reason(retraction_id, reason_id)
    CK  = {retraction_id, reason_id}
    No non-key attributes at all.
```

Option B is chosen. It reaches 1NF *and* avoids the 2NF violation Option A
creates, in one step.

### 3.4 Why `retraction_reason` is automatically in 3NF

```
retraction_reason(retraction_id, reason_id)
    CK = {retraction_id, reason_id}   (both attributes)
    Non-key attributes: NONE
```

With no non-key attributes there is nothing that could depend partially or
transitively on anything. The table is in 3NF — and in fact in BCNF — vacuously.

**This is the "pure junction" case.** Contrast it with `authorship` in §5.7, which
resolves an M:N *and* carries its own attributes, making it an *associative
entity* rather than a pure junction. Being able to draw that distinction is worth
a mark.

### 3.5 What the fix buys, concretely

| Query | With packed string | With the junction |
|-------|--------------------|-------------------|
| "Every retraction caused by a paper mill" | `WHERE reason LIKE '%Paper Mill%'` — full scan, and matches `'Paper Mill Suspected'` too | Indexed join on `reason_id` |
| "Count retractions per reason" | Impossible without splitting in application code | `GROUP BY reason_id` |
| "Prevent the same reason twice on one notice" | Impossible | Composite PK enforces it |
| Storage | 511 chars max per row, text repeated across rows | `SMALLINT` FK per link |

The third row is the one to emphasise: the packed string could not express the
constraint at all. Normalisation did not merely tidy the data, it made a rule
*enforceable*.

---

## 4. `venue_listing` — why a table beats two columns

### 4.1 The tempting wrong design

```
venue_wrong(venue_id, name, publisher, ugc_care_status, doaj_status)
```

### 4.2 Why it fails

`ugc_care_status` does not depend on `venue_id` alone in any meaningful sense — it
depends on the **pair** (venue, list). The moment a third list is needed (Scopus,
Web of Science, PubMed) the table needs a new column, and the "FD" being modelled
is really:

```
{venue_id, list_name} → status, checked_date, source_url
```

A design that encodes `list_name` in *column names* rather than in *data* cannot
represent that FD. It is an instance of encoding data in schema.

### 4.3 The 3NF design

```
venue_listing(listing_id, venue_id, list_name, status, checked_date, source_url)

FDs:
    listing_id              → venue_id, list_name, status, checked_date, source_url
    {venue_id, list_name}   → listing_id, status, checked_date, source_url

CK  = {listing_id}, {venue_id, list_name}
PK  = {listing_id}
```

**3NF check.** Take `{venue_id, list_name}` as the key being tested. `status`,
`checked_date` and `source_url` each depend on the whole pair — a journal's DOAJ
status tells you nothing about its UGC-CARE status. No non-key attribute
determines another. **3NF holds.**

**Enforced in the schema by** `UNIQUE KEY uq_venue_listing (venue_id, list_name)`,
tested in `tests/test_schema.py::TestVenueListingNormalisation`.

---

## 5. Core table derivations

### 5.1 `paper`

```
paper(paper_id, doi, openalex_id, pubmed_id, title, pub_year, venue_id,
      article_type, is_retracted, retraction_checked_at, refs_fetched_at,
      retracted_ref_count_d1, created_at, updated_at)

FDs:
    paper_id    → doi, openalex_id, pubmed_id, title, pub_year, venue_id,
                  article_type, is_retracted, retraction_checked_at,
                  refs_fetched_at, retracted_ref_count_d1, created_at, updated_at
    doi         → paper_id            [when doi IS NOT NULL]
    openalex_id → paper_id            [when openalex_id IS NOT NULL]

CK  = {paper_id}, {doi}*, {openalex_id}*
PK  = {paper_id}
      * partial candidate keys — unique only over rows where the value is NOT NULL
```

**1NF.** Every attribute is atomic. No repeating groups. ✓

**2NF.** The PK is a single attribute, so no partial dependency is possible. ✓

**3NF — the interesting part.** The dangerous attribute would be a publisher
column. Consider the rejected design:

```
paper_wrong(paper_id, ..., venue_id, venue_name, venue_publisher)
```

That has:

```
paper_id → venue_id → venue_name → venue_publisher
```

Two transitive dependencies, both 3NF violations. The actual schema stores only
`venue_id` and leaves `name` and `publisher` on `venue`, so the chain stops at the
FK. **3NF holds.** ✓

**Point worth making about the nullable candidate keys.** `doi` is declared
`UNIQUE` but nullable, because 8.17% of Retraction Watch records legitimately have
no DOI (`data-inspection.md` §3). MySQL treats NULLs as distinct in a UNIQUE
index, which gives exactly the needed semantics: unique when present, absent
otherwise. In strict relational terms `{doi}` is therefore a candidate key only
over the subset of rows where it is non-NULL — which is why `paper_id` is the PK
and not `doi`. Tested in
`tests/test_schema.py::TestPaperDoiUniqueness::test_multiple_null_dois_are_allowed`.

### 5.2 `citation` — the self-referencing M:N

```
citation(citing_paper_id, cited_paper_id, source, discovered_at)

FDs:
    {citing_paper_id, cited_paper_id} → source, discovered_at

CK  = {citing_paper_id, cited_paper_id}
PK  = {citing_paper_id, cited_paper_id}
```

**1NF.** Atomic. ✓

**2NF — this one needs a real argument, because the key is composite.** Ask: does
`source` depend on `citing_paper_id` alone? No — the same citing paper can have
some edges discovered via OpenAlex and others via Crossref. Does it depend on
`cited_paper_id` alone? No, for the same reason. `source` is a property of the
**edge**, not of either endpoint. No partial dependency. ✓

**3NF.** Only two non-key attributes, and neither determines the other:
`discovered_at` does not follow from `source`, nor vice versa. ✓

**Additional constraint beyond normalisation:**
`CHECK (citing_paper_id <> cited_paper_id)`. Normalisation says nothing about
this — it is a domain rule. Real upstream data produces self-citations through
ID-merge errors, and a self-loop makes the recursive CTE spin to the depth bound,
inflating every count on the way. Tested in
`tests/test_schema.py::TestCitationConstraints::test_self_citation_is_rejected`.

### 5.3 `retraction`

```
retraction(retraction_id, paper_id, rw_record_id, nature, retraction_date,
           notice_doi, notice_pubmed_id, paywalled, notes, source, ingested_at)

FDs:
    retraction_id                       → all other attributes
    rw_record_id                        → retraction_id            [when NOT NULL]
    {paper_id, nature, notice_doi}      → retraction_id            [when notice_doi NOT NULL]

CK  = {retraction_id}, {rw_record_id}*, {paper_id, nature, notice_doi}*
PK  = {retraction_id}
```

**1NF.** Atomic — *after* the §3 fix extracted `reason`. Before that fix this
table was not in 1NF. ✓

**2NF.** Single-attribute PK. ✓

**3NF.** The attribute to interrogate is `paywalled`. Does it depend on
`notice_doi` rather than on the key? Arguably a given notice DOI has a fixed
paywall state — but `notice_doi` is itself part of a candidate key, so a
dependency on it is a dependency on a key, not a transitive one through a non-key
attribute. No 3NF violation. ✓

`nature` is deliberately an `ENUM` of exactly four values, because inspection
proved the corpus uses exactly four and no others (`data-inspection.md` §2). That
is a domain constraint, not a normalisation matter, but it is the reason the
ingest *reports* an unexpected value rather than coercing it: a new value means
the upstream vocabulary changed and the ENUM needs a migration.

**Two candidate keys exist for a reason.** `rw_record_id` is the idempotency
anchor used by the daily re-import; `{paper_id, nature, notice_doi}` catches
duplicates arriving from a different source with no RW record id. Both are tested
in `tests/test_schema.py::TestRetractionIdempotency`.

### 5.4 `report_item` — the weak entity

Expanding the sketch in `docs/05` §3.1.

**UNF — the naive design:**

```
report_item_unf(report_id, user_email, user_name, paper_doi, paper_title,
                venue_name, venue_issn, ugc_care_status, flags[multi-valued],
                risk_score, retraction_reason)
```

**Four problems, one per normal form step:**

| Problem | Violates |
|---------|----------|
| `flags` is a repeating group | 1NF |
| `paper_title` depends on `paper_id`, part of the key | 2NF |
| `user_email`, `user_name` depend on the *report's* user, not on the item | 2NF |
| `ugc_care_status` depends on `venue_id`, which depends on `paper_id` | 3NF |

**Step 1 — 1NF.** Replace the `flags` repeating group with a single `verdict`
enum per item, plus the per-depth chain counters as separate atomic columns
(`chain_retracted_d1`, `_d2`, `_d3`). Now atomic.

**Step 2 — 2NF.** The key is `(report_id, item_seq)`. `paper_title` depends only
on `paper_id` — and `paper_id` is not even part of the key, it is a non-key FK.
Move title to `paper`. `user_email` and `user_name` depend on `report_id` alone,
a *part* of the composite key → partial dependency → move to `app_user`, reached
via `submission`.

**Step 3 — 3NF.** `ugc_care_status` depends on `venue_id` → `paper_id`, a chain
through two non-key attributes. Move to `venue_listing` (§4).

**Resulting FDs:**

```
report_item(report_id, item_seq, paper_id, raw_reference, reference_type,
            verdict, match_confidence, match_method, risk_score,
            chain_retracted_d1..d3, chain_total_d1..d3,
            refs_data_available, details_json)

FDs:
    {report_id, item_seq} → paper_id, raw_reference, reference_type, verdict,
                            match_confidence, match_method, risk_score,
                            chain_retracted_d1, chain_retracted_d2,
                            chain_retracted_d3, chain_total_d1, chain_total_d2,
                            chain_total_d3, refs_data_available, details_json

CK  = {report_id, item_seq}
PK  = {report_id, item_seq}
```

**2NF re-check on the final design.** Does any non-key attribute depend on
`report_id` alone? `verdict`, `risk_score`, `match_confidence` are all per-item,
not per-report. On `item_seq` alone? `item_seq` is meaningless outside its report.
No partial dependencies. ✓

**3NF re-check.** Does `risk_score` depend on `verdict` rather than on the key?
This is the subtle one. The *scoring function* uses verdict as an input, but two
items with the same verdict can carry different risk scores — a `CHAIN_RISK` item
with 5 retracted references at depth 1 scores higher than one with 1. So
`verdict → risk_score` does **not** hold. No transitive dependency. ✓

**Why it is a weak entity:**

1. Its PK **includes the owner's key** (`report_id`). `item_seq` alone is a
   *partial key* — "item 3" is meaningless without knowing which report.
2. `ON DELETE CASCADE` from `integrity_report`: existence-dependent.

Both tested in `tests/test_schema.py::TestWeakEntity`, including a test proving
`item_seq = 1` can coexist across two different reports.

### 5.5 `submission`

```
submission(submission_id, public_id, user_id, ip_hash, source_kind,
           requested_depth, deep_scan, reference_count, status, stage,
           progress_pct, status_detail, created_at, completed_at)

FDs:
    submission_id → all other attributes
    public_id     → submission_id

CK  = {submission_id}, {public_id}
PK  = {submission_id}
```

**1NF / 2NF.** Atomic; single-attribute PK. ✓

**3NF.** Interrogate `stage` and `progress_pct` against `status`. Does
`status → stage` hold? No: `status = 'MATCHING'` can carry different `stage`
detail strings across submissions, and `progress_pct` varies continuously within
one status. They are independent observations of job state, not derivable from
each other. ✓

**Why two identifiers.** `submission_id` is the internal `AUTO_INCREMENT` key;
`public_id` is a ULID used in URLs. Sequential public identifiers let anyone
enumerate the table by walking `/submissions/1`, `/submissions/2`
(`DECISIONS.md` S7). The surrogate/public split is a security decision, not a
normalisation one — say so explicitly rather than letting it look like redundancy.

**Why `user_id` is nullable.** Anonymous submissions are permitted
(`DECISIONS.md` A4). Nullable FK, not a sentinel "anonymous user" row.

### 5.6 `integrity_report`

```
integrity_report(report_id, submission_id, public_id, max_depth_used,
                 summary_risk_score, risk_band, is_partial, needs_recompute,
                 method_version, rw_data_asof, nodes_visited, created_at,
                 recomputed_at)

FDs:
    report_id     → all other attributes
    submission_id → report_id          [1:1 — enforced by uq_report_submission]
    public_id     → report_id

CK  = {report_id}, {submission_id}, {public_id}
PK  = {report_id}
```

**3NF — one genuine violation, accepted deliberately.**

```
summary_risk_score → risk_band
```

This FD **does** hold: the band is a pure function of the score (0–15 Low, 16–40
Moderate, 41–70 High, 71–100 Critical, per `DECISIONS.md` A5b). A non-key
attribute determining another non-key attribute is a **transitive dependency and
a textbook 3NF violation.**

It is kept anyway, for two reasons worth stating plainly:

1. The band thresholds are configuration, not schema. Storing the band records
   *which* banding produced this report, alongside `method_version`. A report
   generated under v1 thresholds stays interpretable after a recalibration.
2. Recomputing the band on every render means every query that displays a report
   must know the thresholds.

**Declare this in the viva rather than hoping nobody notices.** "This is a
deliberate 3NF violation. Here is the FD that violates it, here is why we accept
it, and here is `sp_recompute_report_risk` which keeps it consistent." That is a
much stronger answer than being caught.

### 5.7 `authorship` and `affiliation` — associative entities

```
authorship(paper_id, author_id, author_order, is_corresponding)

FDs:
    {paper_id, author_id} → author_order, is_corresponding

CK  = {paper_id, author_id}
```

**2NF.** Does `author_order` depend on `paper_id` alone? No — different authors on
the same paper hold different positions. On `author_id` alone? No — the same
author is first on one paper and third on another. Both attributes are properties
of the **pairing**. ✓

**3NF.** Does `author_order → is_corresponding`? Not reliably — the corresponding
author is often first, often last, sometimes neither. No dependency. ✓

```
affiliation(author_id, institution_id, from_year, to_year)

FDs:
    {author_id, institution_id} → from_year, to_year

CK  = {author_id, institution_id}
```

Same argument. The year range is a property of the pairing, because affiliation is
time-bounded — an author's institution at the time of one paper is not their
institution forever.

**The distinction to draw in the viva:** `authorship` and `affiliation` carry
their own attributes, so they are **associative entities**. `retraction_reason`
(§3.4) carries none, so it is a **pure junction**. Both resolve an M:N; only the
first two are entities in their own right.

### 5.8 `app_user`

```
app_user(user_id, public_id, email, password_hash, display_name,
         is_email_verified, role, created_at, last_login_at)

FDs:
    user_id   → all other attributes
    public_id → user_id
    email     → user_id

CK  = {user_id}, {public_id}, {email}
PK  = {user_id}
```

**3NF.** No non-key attribute determines another. `is_verified` does not follow
from `role`; `display_name` does not follow from `email`. ✓

**Note what is absent:** there is no `date_of_birth` column anywhere in the
schema. That is a design decision, not an omission — `DECISIONS.md` S5 avoids DPDP
verifiable-parental-consent obligations by never collecting age data at all.

### 5.9 `venue`, `journal`, `conference` — the EER specialisation

```
venue(venue_id, name, issn_l, publisher, openalex_id, venue_kind, created_at)
    FDs: venue_id → name, issn_l, publisher, openalex_id, venue_kind, created_at
         issn_l   → venue_id        [when NOT NULL]
    CK = {venue_id}, {issn_l}*

journal(venue_id, print_issn, electronic_issn, is_open_access, first_year)
    FDs: venue_id → print_issn, electronic_issn, is_open_access, first_year
    CK = {venue_id}

conference(venue_id, series_name, acronym, edition_year, location)
    FDs: venue_id → series_name, acronym, edition_year, location
    CK = {venue_id}
```

All three are in 3NF by the single-attribute-PK argument.

**The structural point.** In `journal` and `conference`, `venue_id` is
simultaneously the **PK and the FK**. That shared key is what makes this an EER
specialisation rather than an ordinary 1:N relationship — it enforces at most one
subtype row per supertype row, and makes the subtype unable to exist without its
supertype.

**Why specialise at all?** `print_issn` is meaningless for a conference;
`edition_year` and `location` are meaningless for a journal. The alternative —
putting all of them on `venue` as nullable columns — would mean every query
carries columns that are structurally NULL for most rows, and nothing would stop a
journal row acquiring a conference location. Tested in
`tests/test_schema.py::TestEerSpecialisation`.

---

## 6. Summary — every table, its key, its normal form

| Table | Primary key | Other CKs | NF | Note |
|-------|-------------|-----------|----|------|
| `venue` | `venue_id` | `issn_l`*, `openalex_id`* | 3NF | |
| `journal` | `venue_id` | — | 3NF | EER subtype; PK = FK |
| `conference` | `venue_id` | — | 3NF | EER subtype; PK = FK |
| `venue_listing` | `listing_id` | `{venue_id, list_name}` | 3NF | §4 |
| `paper` | `paper_id` | `doi`*, `openalex_id`* | 3NF | §5.1 |
| `citation` | `{citing, cited}` | — | 3NF | Self-ref M:N, §5.2 |
| `author` | `author_id` | `orcid`*, `openalex_id`* | 3NF | |
| `authorship` | `{paper_id, author_id}` | — | 3NF | Associative, §5.7 |
| `institution` | `institution_id` | `ror_id`*, `openalex_id`* | 3NF | |
| `affiliation` | `{author_id, institution_id}` | — | 3NF | Associative, §5.7 |
| `reason_vocabulary` | `reason_id` | `reason_text` | 3NF | §3.3 |
| `retraction` | `retraction_id` | `rw_record_id`*, `{paper_id, nature, notice_doi}`* | 3NF | §5.3 |
| `retraction_reason` | `{retraction_id, reason_id}` | — | BCNF | Pure junction, §3.4 |
| `app_user` | `user_id` | `public_id`, `email` | 3NF | §5.8 |
| `submission` | `submission_id` | `public_id` | 3NF | §5.5 |
| `integrity_report` | `report_id` | `submission_id`, `public_id` | **2NF** | Declared violation, §5.6 |
| `report_item` | `{report_id, item_seq}` | — | 3NF | Weak entity, §5.4 |
| `audit_log` | `audit_id` | — | 3NF | |
| `ingest_run` | `run_id` | — | 3NF | |

`*` = candidate key only over rows where the attribute is non-NULL.

**18 of 19 tables are in 3NF. One is deliberately in 2NF** — `integrity_report`,
because `summary_risk_score → risk_band`. That is §5.6, and it is declared rather
than hidden.

---

## 7. Deliberate denormalisation — declared, not hidden

`docs/05` §3.3 requires these be stated openly. Undeclared redundancy is a weak
answer; declared redundancy with a named consistency mechanism is a strong one.

| Attribute | Table | Why | Kept correct by |
|-----------|-------|-----|-----------------|
| `is_retracted` | `paper` | Joining `retraction` on every reference render is unaffordable | `trg_after_insert_retraction` (Phase 2); `recompute_is_retracted()` for bulk backfill |
| `retracted_ref_count_d1` | `paper` | Read by the depth-3 pruning rule; recomputing per traversal is wasteful | Trigger on `citation` / `retraction` (Phase 2) |
| `summary_risk_score` | `integrity_report` | Running the recursive CTE across every reference on each page view is unaffordable | `sp_recompute_report_risk`; `needs_recompute` flag marks it stale |
| `risk_band` | `integrity_report` | See §5.6 — records which banding produced this report | Same procedure |
| `chain_retracted_d1..d3` | `report_item` | The recursive CTE's output, stored so the report renders without re-traversing | `sp_generate_report` |

**The sentence to have ready:** *"Yes, that is redundant, deliberately, for
performance. Here is the trigger that keeps it consistent, and here is the test
that proves the trigger fires."*

---

## 8. What to do with this document

1. **Work through §3 by hand.** Write the UNF table, strike out the repeating
   group, draw the decomposition. That is the one the examiner is most likely to
   ask for.
2. **Memorise the §2 shortcut** — single-attribute PK means trivially 2NF. It lets
   you answer most "is this in 2NF?" questions in one sentence.
3. **Know the four composite-key tables cold** (`citation`, `authorship`,
   `affiliation`, `report_item`), because those are where a real 2NF argument is
   needed.
4. **Rehearse the §5.6 admission.** Volunteering a known violation with its
   justification reads as mastery. Being caught in one reads as the opposite.
5. **Produce a handwritten version** of §3 and §5.4 on paper, photograph it, and
   save it as `docs/design/normalisation-handwritten.pdf`. Some examiners
   specifically want to see the derivation in your own hand.
