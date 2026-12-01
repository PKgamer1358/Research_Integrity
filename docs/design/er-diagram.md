# ER Diagram — Research Integrity Checker

**Drafted from:** `migrations/001_init.sql` (the authoritative schema)
**Date:** 2026-10-02
**Status:** DRAFT — Nishchith must redraw this by hand before the viva.

> **Why you must redraw it:** the examiner will point at a relationship and ask
> you to justify it. A diagram you generated is a diagram you cannot defend. Use
> this as the structure, then rebuild it in dbdiagram.io or draw.io so you have
> touched every line yourself.

---

## 1. Overview — all 19 entities and their relationships

```mermaid
erDiagram
    venue      ||--o| journal        : "specialises to"
    venue      ||--o| conference     : "specialises to"
    venue      ||--o{ venue_listing  : "appears on"
    venue      ||--o{ paper          : "publishes"

    paper      ||--o{ citation       : "cites (as citing)"
    paper      ||--o{ citation       : "is cited by (as cited)"
    paper      ||--o{ authorship     : "written by"
    author     ||--o{ authorship     : "writes"
    author     ||--o{ affiliation    : "affiliated with"
    institution||--o{ affiliation    : "hosts"

    paper      ||--o{ retraction     : "has notice"
    retraction ||--o{ retraction_reason  : "cites reason"
    reason_vocabulary ||--o{ retraction_reason : "used by"

    app_user   ||--o{ submission     : "submits"
    submission ||--|| integrity_report : "produces"
    integrity_report ||--o{ report_item : "contains"
    paper      ||--o{ report_item     : "assessed in"

    app_user   ||--o{ audit_log      : "acts in"
```

**Note on `citation`:** it appears twice above because it is a **self-referencing
M:N** relationship — the same `paper` table on both ends. Mermaid cannot draw a
self-loop cleanly, so it is shown as two edges into the junction. On your
hand-drawn version, draw it as a single recursive relationship looping from
`paper` back to `paper` through the `citation` diamond.

---

## 2. Required constructs — where each one lives

The synopsis asks for specific ER constructs. Point at these in the viva:

| Construct | Where | How to recognise it |
|-----------|-------|---------------------|
| **Strong entity** | `paper`, `author`, `institution`, `venue`, `retraction`, `app_user`, `submission`, `integrity_report`, `audit_log` | Own surrogate PK, exists independently |
| **Weak entity** | `report_item` | PK is `(report_id, item_seq)` — includes the owner's key. `item_seq` alone is only a *partial* key. Cascades on parent delete |
| **Associative entity** | `authorship`, `affiliation` | Resolve an M:N *and* carry their own attributes (`author_order`, year range) |
| **Pure junction** | `retraction_reason` | Resolves M:N with no extra attributes — contrast with the associative ones above |
| **Self-referencing M:N** | `citation` | `citing_paper_id` and `cited_paper_id` both FK to `paper` |
| **EER specialisation (supertype)** | `venue` | Holds only what is common to all venue kinds |
| **EER specialisation (subtypes)** | `journal`, `conference` | `venue_id` is simultaneously PK **and** FK — that is what makes it a specialisation rather than an ordinary 1:N |
| **1:1 relationship** | `submission` ↔ `integrity_report` | `uq_report_submission` enforces at most one report per submission |

---

## 3. Cluster detail — venue and its specialisation

```mermaid
erDiagram
    venue {
        bigint venue_id PK
        varchar name
        varchar issn_l UK "nullable"
        varchar publisher
        varchar openalex_id UK
        enum venue_kind
        datetime created_at
    }
    journal {
        bigint venue_id PK_FK "PK and FK = specialisation"
        varchar print_issn
        varchar electronic_issn
        boolean is_open_access
        smallint first_year
    }
    conference {
        bigint venue_id PK_FK "PK and FK = specialisation"
        varchar series_name
        varchar acronym
        smallint edition_year
        varchar location
    }
    venue_listing {
        bigint listing_id PK
        bigint venue_id FK
        enum list_name "UGC_CARE DOAJ SCOPUS WOS PUBMED"
        enum status
        date checked_date
        varchar source_url
    }

    venue ||--o| journal       : "specialises to"
    venue ||--o| conference    : "specialises to"
    venue ||--o{ venue_listing : "appears on"
```

**Viva point on `venue_listing`:** this is a table, not two columns on `venue`,
because `status` depends on the **combination** of venue and list. A journal can
be in DOAJ but not UGC-CARE. Putting `ugc_care_status` and `doaj_status` on
`venue` would violate 3NF the moment a third list is added. See
`docs/design/normalisation.md` §4.

---

## 4. Cluster detail — paper and the citation graph

```mermaid
erDiagram
    paper {
        bigint paper_id PK
        varchar doi UK "nullable - 8.17% have none"
        varchar openalex_id UK
        varchar pubmed_id
        varchar title "FULLTEXT indexed"
        smallint pub_year
        bigint venue_id FK
        varchar article_type
        boolean is_retracted "DENORMALISED - trigger maintained"
        datetime retraction_checked_at
        datetime refs_fetched_at "NULL = not yet asked"
        int retracted_ref_count_d1 "DENORMALISED - trigger maintained"
        datetime created_at
        datetime updated_at
    }
    citation {
        bigint citing_paper_id PK_FK
        bigint cited_paper_id PK_FK
        enum source "openalex crossref s2"
        datetime discovered_at
    }

    paper ||--o{ citation : "cites (citing_paper_id)"
    paper ||--o{ citation : "cited by (cited_paper_id)"
```

**Viva points on `citation`:**

- Composite PK `(citing_paper_id, cited_paper_id)` serves **forward traversal** —
  the recursive CTE's main access path.
- The separate index `idx_citation_cited` serves **reverse traversal** ("who cites
  this retracted paper?"). Without it that query is a full scan.
- `CHECK (citing_paper_id <> cited_paper_id)` rejects self-citation. Real upstream
  data produces these through ID-merge errors, and a self-loop makes the recursive
  CTE spin to the depth bound, inflating every count on the way.

**Viva point on the two denormalised columns:** `is_retracted` and
`retracted_ref_count_d1` are deliberately redundant, declared as such in
`docs/05` §3.3. The honest answer to "isn't that redundant?" is: *yes,
deliberately, for performance, and here is the trigger that keeps it consistent.*

**Viva point on `refs_fetched_at`:** NULL is meaningful. It distinguishes "this
paper has no outgoing references" from "we have not yet asked OpenAlex for them."
That matters because 41% of sampled works genuinely have zero `referenced_works`
(`docs/design/data-inspection.md` §10.1), and conflating the two would let a
coverage gap masquerade as a clean result.

---

## 5. Cluster detail — author and institution

```mermaid
erDiagram
    author {
        bigint author_id PK
        varchar display_name
        varchar orcid UK
        varchar openalex_id UK
        datetime created_at
    }
    authorship {
        bigint paper_id PK_FK
        bigint author_id PK_FK
        smallint author_order "own attribute = associative"
        boolean is_corresponding "own attribute = associative"
    }
    institution {
        bigint institution_id PK
        varchar display_name
        char country_code
        varchar ror_id UK
        varchar openalex_id UK
        text raw_affiliation_text "TEXT - reaches 3968 chars"
    }
    affiliation {
        bigint author_id PK_FK
        bigint institution_id PK_FK
        smallint from_year "own attribute = associative"
        smallint to_year "own attribute = associative"
    }

    author      ||--o{ authorship  : "writes"
    author      ||--o{ affiliation : "affiliated with"
    institution ||--o{ affiliation : "hosts"
```

**Viva point:** `authorship` and `affiliation` are **associative entities**, not
plain junctions, because each carries its own attributes. `authorship.author_order`
is semantically loaded in academia — first and last author positions mean specific
things. `affiliation`'s year range exists because affiliation is time-bounded: an
author's institution at the time of one paper is not their institution forever.
Contrast with `retraction_reason` in §6, which is a pure junction.

---

## 6. Cluster detail — retraction and the 1NF fix

```mermaid
erDiagram
    retraction {
        bigint retraction_id PK
        bigint paper_id FK
        varchar rw_record_id UK "idempotency anchor"
        enum nature "Retraction Correction ExpressionOfConcern Reinstatement"
        date retraction_date
        varchar notice_doi
        varchar notice_pubmed_id
        enum paywalled
        text notes
        enum source
        datetime ingested_at
    }
    reason_vocabulary {
        smallint reason_id PK
        varchar reason_text UK "112 controlled terms"
        datetime created_at
    }
    retraction_reason {
        bigint retraction_id PK_FK
        smallint reason_id PK_FK
    }

    paper             ||--o{ retraction        : "has notice"
    retraction        ||--o{ retraction_reason : "cites reason"
    reason_vocabulary ||--o{ retraction_reason : "used by"
```

**This cluster is your strongest normalisation story.** `docs/05` §4's DDL sketch
declared `reason VARCHAR(1000)`, storing the upstream CSV's semicolon-joined list
verbatim. Inspection of the real corpus found that field holds **up to 17 values
drawn from a 112-term controlled vocabulary**
(`docs/design/data-inspection.md` §4) — a textbook 1NF violation, because the
column is not atomic.

`reason_vocabulary` + `retraction_reason` is the fix. Full derivation in
`docs/design/normalisation.md` §5.

**Viva point on `nature`:** exactly four values, because inspection proved the
corpus uses exactly four and no others. The 162 `Reinstatement` rows are why
`trg_after_insert_retraction` must flip `is_retracted` **back** to FALSE as well
as forward to TRUE.

**Viva point on `rw_record_id`:** this is the idempotency anchor. It is what makes
the daily re-import add no rows on a second run, and therefore what stops the
retraction trigger double-firing.

---

## 7. Cluster detail — user, submission, report, and the weak entity

```mermaid
erDiagram
    app_user {
        bigint user_id PK
        char public_id UK "ULID - never sequential"
        varchar email UK
        varchar password_hash
        varchar display_name
        boolean is_email_verified
        enum role
        datetime created_at
        datetime last_login_at
    }
    submission {
        bigint submission_id PK
        char public_id UK
        bigint user_id FK "nullable - anonymous allowed"
        char ip_hash "hashed - raw IP is personal data"
        enum source_kind
        tinyint requested_depth
        boolean deep_scan
        int reference_count
        enum status "11-state machine"
        varchar stage
        tinyint progress_pct
        varchar status_detail
        datetime created_at
        datetime completed_at
    }
    integrity_report {
        bigint report_id PK
        bigint submission_id FK_UK "1:1"
        char public_id UK
        tinyint max_depth_used
        decimal summary_risk_score "DENORMALISED"
        enum risk_band
        boolean is_partial
        boolean needs_recompute
        varchar method_version
        datetime rw_data_asof "freshness stamp"
        int nodes_visited
        datetime created_at
        datetime recomputed_at
    }
    report_item {
        bigint report_id PK_FK "owner key - WEAK ENTITY"
        int item_seq PK "partial key"
        bigint paper_id FK "nullable - unresolvable refs"
        text raw_reference
        enum reference_type
        enum verdict "7 states"
        decimal match_confidence
        enum match_method
        decimal risk_score
        int chain_retracted_d1
        int chain_retracted_d2
        int chain_retracted_d3
        int chain_total_d1
        int chain_total_d2
        int chain_total_d3
        boolean refs_data_available
        json details_json
    }

    app_user         ||--o{ submission       : "submits"
    submission       ||--|| integrity_report : "produces"
    integrity_report ||--o{ report_item      : "contains"
    paper            ||--o{ report_item      : "assessed in"
```

**Viva points on `report_item` — the weak entity:**

1. Its PK `(report_id, item_seq)` **includes the owner's key**. `item_seq` alone
   is a *partial* key — "item 3" is meaningless without knowing which report.
2. `ON DELETE CASCADE` from `integrity_report`: existence-dependent. Deleting the
   report must delete its items, because an item cannot exist alone.
3. Both properties are tested in `tests/test_schema.py::TestWeakEntity`.

**Viva point on why `submission` is separate from `integrity_report`:** so that a
submission which failed *before* producing a report is still representable.
Collapsing them would make `FAILED_EXTRACTION` unstorable.

**Viva point on `verdict`:** seven states, not six. `DECISIONS.md` A2 adds
`NOT_APPLICABLE` and declares itself the single source of truth over `docs/05`
§4's six-value sketch. Justified by real data: the corpus holds 586 Book Chapter
and 141 Guideline rows which must not be scored on the same axis as research
articles. `NOT_APPLICABLE` ("this kind of thing is not retractable") is distinct
from `UNVERIFIABLE` ("we could not check").

**Viva point on `ip_hash` and the absent `date_of_birth`:** both are privacy
design decisions, not oversights. Raw IPs are personal data under DPDP, and a
hash suffices for rate-limit keying. No date of birth is collected anywhere
(`DECISIONS.md` S5), which avoids DPDP verifiable-parental-consent obligations
entirely.

---

## 8. Support table

```mermaid
erDiagram
    audit_log {
        bigint audit_id PK
        bigint user_id FK "nullable - SET NULL on user delete"
        varchar action
        varchar entity
        varchar entity_id
        varchar detail
        datetime created_at
    }
    ingest_run {
        bigint run_id PK
        varchar job_name
        datetime started_at
        datetime finished_at
        enum outcome "RUNNING SUCCESS FAILED"
        int rows_read
        int rows_inserted
        int rows_updated
        int rows_skipped
        datetime source_asof
        varchar detail
    }

    app_user ||--o{ audit_log : "acts in"
```

**Viva point on `audit_log.user_id`:** nullable with `ON DELETE SET NULL`.
Deleting a user must not erase the audit history of what happened, but must detach
their identity from it. That is the difference between data deletion and evidence
destruction.

**Viva point on `ingest_run`:** not in `docs/05`'s entity list — added because
`docs/04` §8 requires surfacing "timestamp of last successful RW pull" on the
admin page *and* in report footers, and `integrity_report.rw_data_asof` had no
source without it. Mention it as a design refinement, same as `docs/05` §2 does
for `submission` and `audit_log`.

---

## 9. Checklist before you redraw

When you rebuild this by hand, make sure your version shows:

- [ ] All 19 entities
- [ ] `citation` as a **single self-loop** on `paper`, not two edges
- [ ] `report_item` visually marked as a **weak entity** (double rectangle in
      Chen notation, or a note in crow's-foot)
- [ ] `journal` / `conference` connected to `venue` with a **specialisation
      triangle** (Chen) or clearly labelled as subtypes
- [ ] `authorship` and `affiliation` marked as **associative**, with their
      attributes visible
- [ ] Cardinality on every edge (1:1, 1:N, M:N)
- [ ] Which attributes are PK, FK, and UK
- [ ] The two denormalised columns on `paper` flagged, so you can pre-empt the
      "isn't that redundant?" question

Save your version as `docs/design/er-diagram.png` plus its editable source.
