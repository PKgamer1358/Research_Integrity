# Data Inspection Report

**Inspected by:** Nishchith G A
**Date:** 2026-10-02
**Purpose:** Satisfy `docs/01-PRE-BUILD-CHECKLIST.md` §C — look at the real data before designing the schema against it.

---

## 1. Retraction Watch CSV mirror

| Property | Value |
|----------|-------|
| Source | `https://gitlab.com/crossref/retraction-watch-data` |
| Local path | `data/retraction-watch-data/retraction_watch.csv` (gitignored) |
| Dataset generated | 2026-10-01 |
| File size | 67 MB |
| **Total data rows** | **72,831** |
| Columns | 21 (20 named + 1 unnamed trailing column from a trailing comma on every row) |
| Update cadence | Every working day (per upstream README) |

### 1.1 Column list

```
Record ID, Title, Subject, Institution, Journal, Publisher, Country,
Author, URLS, ArticleType, RetractionDate, RetractionDOI,
RetractionPubMedID, OriginalPaperDate, OriginalPaperDOI,
OriginalPaperPubMedID, RetractionNature, Reason, Paywalled, Notes, <unnamed>
```

**Ingest gotcha:** every row ends with a trailing comma, producing a 21st column with an empty
name. A naive `DictReader` picks this up as key `''`. The ingest must ignore it explicitly.

---

## 2. RetractionNature — exactly 4 distinct values

This is the single most important finding for the verdict model. The whole corpus uses only
four values:

| RetractionNature | Rows | % of corpus | Maps to RIC verdict |
|------------------|------|-------------|---------------------|
| `Retraction` | 67,403 | 92.55% | **RETRACTED** |
| `Expression of concern` | 3,728 | 5.12% | **CONCERN** |
| `Correction` | 1,538 | 2.11% | **CONCERN** (minor) — not a retraction |
| `Reinstatement` | 162 | 0.22% | **Reverses** a prior RETRACTED |

**Schema consequence:** `retraction.nature` can be a 4-value `ENUM`, not a free-text column.

**Trigger consequence:** the 162 `Reinstatement` rows are exactly why
`trg_after_insert_retraction` must handle flipping `paper.is_retracted` back to `FALSE`, not
just forward to `TRUE`. Without that, a reinstated paper would be reported as retracted
forever — a false positive on a paper whose retraction was withdrawn. This is a real case in
the data, not a hypothetical.

---

## 3. DOI availability — drives the matching strategy

| Measure | Rows | % |
|---------|------|---|
| `OriginalPaperDOI` present | 66,881 | 91.83% |
| `OriginalPaperDOI` missing | 5,950 | **8.17%** |
| `RetractionDOI` present | 68,161 | 93.59% |
| `RetractionDOI` missing | 4,670 | 6.41% |
| **Both DOIs missing** | 3,286 | **4.51%** |
| `OriginalPaperPubMedID` usable (not blank/0) | 34,208 | 46.97% |

**Three distinct "missing" representations** for a DOI, per the upstream README and confirmed in
the data: empty string, the literal `unavailable`, and the literal `Unavailable` (different
capitalisation). The `normalise_doi()` utility must map all three to `NULL`, not store them as
DOI strings.

**Schema consequence:** `retraction.original_paper_doi` must be `NULL`-able, and the unique index
on it must be a nullable unique (MySQL allows multiple NULLs in a UNIQUE index — this is what we
want, since 5,950 rows legitimately have no DOI).

**Product consequence:** 8.17% of retraction records cannot be matched by DOI at all. These are
reachable only via title match or PubMed ID. This directly validates the `UNVERIFIABLE` verdict
state — for a meaningful slice of the corpus, "we could not confidently match this" is the
honest answer, and collapsing it into `CLEAN` would hide real retractions.

**Sample DOIs observed** (note mixed case — normalisation required):
```
10.1016/j.micpro.2020.103534
10.1002/JSC.2630
10.1111/COIN.12314
10.1002/MGG3.1125
```

---

## 4. The `Reason` field — a textbook 1NF violation

This is the clearest normalisation story in the whole dataset.

| Measure | Value |
|---------|-------|
| Distinct reason values across the corpus | **112** (controlled vocabulary) |
| Reasons per row — minimum | 1 |
| Reasons per row — most common | 3 (16,057 rows) |
| Reasons per row — **maximum** | **17** |
| Max raw string length of the `Reason` cell | 511 chars |

Distribution of reasons-per-row:

| Reasons on one row | Row count |
|--------------------|-----------|
| 1 | 12,302 |
| 2 | 13,190 |
| 3 | 16,057 |
| 4 | 7,228 |
| 5 | 7,442 |
| 6 | 4,622 |
| 7 | 2,363 |
| 8 | 3,012 |
| 9 | 5,114 |
| 10 | 328 |
| 11 | 1,123 |
| 12–17 | 44 |

### Top 25 reasons by frequency

| Reason | Occurrences |
|--------|-------------|
| Investigation by Journal/Publisher | 32,417 |
| Unreliable Results and/or Conclusions | 22,097 |
| Investigation by Third Party | 18,120 |
| Concerns/Issues about Data | 15,979 |
| Concerns/Issues about Referencing/Attributions | 15,363 |
| Notice - Limited or No Information | 12,118 |
| Compromised Peer Review | 11,985 |
| Paper Mill | 11,798 |
| Concerns/Issues about Peer Review | 11,737 |
| Concerns/Issues about Results and/or Conclusions | 10,076 |
| Computer-Aided Content or Computer-Generated Content | 9,337 |
| Date of Article and/or Notice Unknown | 7,028 |
| Duplication of/in Image | 5,738 |
| Breach of Policy by Author | 4,792 |
| Removed | 4,076 |
| Objections by Author(s) | 3,977 |
| Investigation by Company/Institution | 3,841 |
| Euphemisms for Plagiarism | 3,833 |
| Duplication of/in Article | 3,727 |
| Concerns/Issues about Image | 3,667 |
| Rogue Editor | 3,624 |
| Author Unresponsive | 3,445 |
| Concerns/Issues about Authorship/Affiliation | 3,182 |
| Plagiarism of/in Article | 2,901 |
| Lack of IRB/IACUC Approval and/or Compliance | 2,666 |

### Normalisation implication (grade-relevant)

Storing `Reason` as a single `VARCHAR` cell containing `"A;B;C"` is a **direct 1NF violation** —
the column is not atomic. The correct design is:

```
retraction (1) ──< retraction_reason >── (1) reason_vocabulary
```

- `reason_vocabulary` — 112 rows, the controlled vocabulary, one row per distinct reason
- `retraction_reason` — junction table, composite PK `(retraction_id, reason_id)`

This is a genuine, data-driven many-to-many that we can point at in the viva. The same argument
applies to `Subject` (max 10 per row), `Author` (max 88 per row), `Country`, and `ArticleType`.

**For the normalisation write-up:** this is the UNF → 1NF step, with real numbers behind it.
We are not inventing a contrived example — the upstream data genuinely ships 17 semicolon-joined
reasons in a single cell.

---

## 5. Other multi-valued fields

| Field | Max values per row | Distinct values observed | Normalisation |
|-------|--------------------|--------------------------|---------------|
| `Reason` | 17 | 112 | Junction table (above) |
| `Subject` | 10 | — | Junction table |
| `Author` | **88** | — | Junction table → `author` + `authorship` (see §10.7) |
| `Country` | — | — | Junction table (low priority for v1) |
| `ArticleType` | — | **26** | Lookup table → drives `NOT_APPLICABLE` verdict |

### ArticleType distribution (top 12 of 26)

| ArticleType | Occurrences | RIC treatment |
|-------------|-------------|---------------|
| Research Article | 49,940 | Normal verification |
| Conference Abstract/Paper | 14,117 | Normal verification |
| Clinical Study | 3,137 | Normal verification |
| Review Article | 2,871 | Normal verification |
| Meta-Analysis | 911 | Normal verification |
| Case Report | 895 | Normal verification |
| Book Chapter/Reference Work | 586 | **NOT_APPLICABLE** candidate |
| Letter | 540 | Normal verification |
| Article in Press | 533 | Normal verification |
| Commentary/Editorial | 466 | Normal verification |
| Revision | 279 | Normal verification |
| Guideline | 141 | **NOT_APPLICABLE** candidate |

**Consequence:** the `NOT_APPLICABLE` verdict from `DECISIONS.md` A2 is justified by real data —
books, reference works, and guidelines appear in the corpus and should not be scored on the same
axis as research articles.

---

## 6. Max observed text lengths — drives column sizing

| Field | Max chars observed | Proposed column type | Rationale |
|-------|--------------------|----------------------|-----------|
| `Title` | 392 | `VARCHAR(512)` | Headroom for future rows |
| `Subject` | 263 | normalise | junction table |
| `Institution` | **3,968** | `TEXT` | Exceeds any sane VARCHAR |
| `Journal` | 455 | `VARCHAR(512)` | |
| `Publisher` | 500 | `VARCHAR(512)` | |
| `Country` | 250 | normalise | junction table |
| `Author` | **1,498** | normalise | junction table |
| `URLS` | 545 | `VARCHAR(1024)` | |
| `ArticleType` | 56 | lookup FK | |
| `RetractionDOI` | 68 | `VARCHAR(255)` | DOIs can be long; 255 is standard |
| `OriginalPaperDOI` | 68 | `VARCHAR(255)` | |
| `RetractionNature` | 21 | `ENUM(4 values)` | Exactly 4 values exist |
| `Reason` | 511 | normalise | junction table |
| `Notes` | 1,348 | `TEXT` | |

**Note on `utf8mb4`:** MySQL's index key limit is 3072 bytes, and under `utf8mb4` each char can
take 4 bytes. So `VARCHAR(768)` is the maximum indexable single-column length. All proposed
indexed columns above are well under that.

---

## 7. Date format — needs explicit parsing

Raw samples:

```
RetractionDate      OriginalPaperDate
2/9/2024 0:00       12/1/2020 0:00
6/1/2026 0:00       1/28/2025 0:00
6/25/2026 0:00      4/28/2020 0:00
```

Format is `M/D/YYYY H:MM` — **US month-first ordering**, no zero padding, time component always
`0:00`. MySQL will not parse this with an implicit cast.

**Ingest consequence:** parse explicitly with `datetime.strptime(value, "%m/%d/%Y %H:%M")` and
insert as a `DATE` (the time is always midnight, so a `DATETIME` would store noise). Handle
blanks and the `Date of Article and/or Notice Unknown` reason code — 7,028 rows carry that
reason, so some dates will be missing or placeholder.

---

## 8. `Paywalled` field

| Value | Rows |
|-------|------|
| `No` | 70,964 |
| `Yes` | 1,640 |
| `Unknown` | 227 |

Three values → `ENUM('No','Yes','Unknown')`. Low product importance but trivially cheap to store.

---

## 9. Summary of schema decisions driven by this inspection

1. `retraction.nature` → `ENUM('Retraction','Expression of concern','Correction','Reinstatement')`
2. `retraction.original_paper_doi` → `VARCHAR(255) NULL`, nullable UNIQUE index (8.17% are legitimately NULL)
3. `normalise_doi()` must map `''`, `'unavailable'`, `'Unavailable'` → `NULL`
4. `Reason` → junction table `retraction_reason` + vocabulary table `reason_vocabulary` (112 rows). This is the headline 1NF fix.
5. `Author` → junction table (max 88 per row)
6. `Subject` → junction table (max 10 per row)
7. `ArticleType` → lookup table (26 values), drives `NOT_APPLICABLE` verdict routing
8. `Institution`, `Notes` → `TEXT` (exceed VARCHAR comfort)
9. Dates → parse `%m/%d/%Y %H:%M`, store as `DATE`
10. Ingest must skip the unnamed 21st column
11. `Reinstatement` handling in `trg_after_insert_retraction` is **mandatory**, validated by 162 real rows

---

## 10. OpenAlex API — live sample inspection

**Sampled:** 100 random Computer Science works, publication years 2020–2025, `type:article`.
**Date sampled:** 2026-10-02. **Endpoint:** `/works` with `sample=100&seed=42`.

### 10.1 `referenced_works` cardinality — the number that drives the traversal budget

| Statistic | Value |
|-----------|-------|
| mean | **19.5** |
| median | **7.0** |
| min | 0 |
| max | 143 |
| p25 | 0 |
| p75 | 35 |
| p90 | 55 |
| **Works with ZERO referenced_works** | **41 / 100 (41.0%)** |

**The 41% finding is the most important result in this report.** Two-fifths of sampled CS works
have no outgoing citation edges recorded in OpenAlex at all. The distribution is heavily
bimodal — a large cluster at zero, then a long tail up to 143.

This is why **mean (19.5) and median (7.0) diverge so sharply**. Quoting the mean alone would
overstate typical connectivity by nearly 3x.

### 10.2 Consequences of the 41% zero-reference rate

1. **The citation-chain feature will be sparse.** For a submission of 50 references, roughly 20
   of them will contribute no depth-2 nodes whatsoever. A `CHAIN_RISK` verdict will therefore be
   rare, and its absence must never be presented as evidence of safety.
2. **The UI must distinguish "no risky citations found" from "we have no citation data for this
   paper."** These are different claims and conflating them is the same class of error as
   rendering `UNVERIFIABLE` as `CLEAN`.
3. **Coverage, not just verdict, belongs in the report.** Each reference should carry whether
   OpenAlex had reference data for it, so the user can calibrate how much the chain analysis is
   worth on their particular bibliography.
4. **This is a genuine limitation to state in the report's "Limitations" section** rather than
   something to paper over. It is an upstream data-coverage property, not a defect in our code.

### 10.3 Traversal budget math (measured, not assumed)

For a 50-reference submission at mean 19.5 refs/work, batched at 50 IDs per list query
(10 credits each):

| Depth | Nodes (pre-dedup) | Credits | Submissions/day against 100,000 cap |
|-------|-------------------|---------|-------------------------------------|
| 1 | 50 | 0 (already held) | — |
| 2 | 975 | 200 | **~500** |
| 3 | 19,012 | 3,810 | **~26** |

**This is materially cheaper than `docs/03` assumed.** The spec estimated ~8,000 credits for an
unpruned depth-3 run and ~12 submissions/day; the measured figure is ~3,810 credits and ~26/day.
The gap is because the spec assumed roughly 40 references per work, where CS papers in this
sample average 19.5 (and median 7).

**Decision impact:** `DECISIONS.md` A1 (default depth 2) and A1b (depth 3 pruned, opt-in) both
remain correct — 26 unpruned depth-3 runs per day is still a hard ceiling that a single
enthusiastic user could exhaust. But the pruning rule is less urgent than the spec implies, and
depth 2 is comfortably affordable at ~500 submissions/day. Keep the decision; relax the anxiety.

### 10.4 `is_retracted` cross-check against the RW CSV

Four DOIs taken from the Retraction Watch CSV were fetched from OpenAlex:

| DOI | `is_retracted` | `referenced_works` |
|-----|----------------|--------------------|
| `10.1016/j.micpro.2020.103534` | `True` | 28 |
| `10.1002/jsc.2630` | `True` | 47 |
| `10.1111/coin.12314` | `True` | 15 |
| `10.1002/mgg3.1125` | `True` | 29 |

**4/4 agreement** between our local RW mirror and OpenAlex's `is_retracted` flag on this sample.
The waterfall's second stage works as designed.

**Bonus signal discovered:** OpenAlex prefixes the `title` of retracted works with the literal
string `"RETRACTED: "`. Example: `"RETRACTED: On viability of detecting malwares online..."`.
This is a cheap secondary confirmation available in the same payload, usable as a tie-breaker
when `is_retracted` and our mirror disagree. Worth recording in the waterfall's per-source
evidence, though **not** as a primary signal — it is a display convention, not a data field, and
could change without notice.

### 10.5 Batched list query — credit saving confirmed

Requested 50 OpenAlex IDs in a single `/works?filter=openalex_id:A|B|C...` call; received all 50.

| Approach | Credits |
|----------|---------|
| 50 singleton fetches | 50 |
| 1 batched list query | **10** |
| **Saving** | **5.0x** |

This confirms the batching rule in `docs/16` §1 rule 8. A regression to singleton fetching would
be functionally invisible and would cost 5x the budget — so the client must have a test that
asserts the credit cost, not just the returned data.

### 10.6 DOI coverage in the OpenAlex sample

91 / 100 sampled works carry a DOI (91.0%) — closely matching the 91.83% `OriginalPaperDOI`
coverage measured in the RW CSV (§3). Consistent across two independent sources, which raises
confidence that ~9% DOI-less references is the real-world rate to design for, not an artefact of
one dataset.

---

## 10.7 `Author` — measured after the column was finally loaded

The `Author` column was inspected in §5 and sized in §6, but the ingester did
not read it, so `author` and `authorship` held **0 rows against 74,787
papers** from migration 001 until 007. Measured on the full CSV:

| Measure | Value |
|---------|-------|
| Rows with a non-empty `Author` | **72,831 / 72,831 — 100%** |
| Total name slots (semicolon-separated) | **309,484** |
| Distinct names | **191,577** |
| Names per row — median / max | **3 / 88** |
| Longest name | 108 chars (fits `VARCHAR(255)`) |
| Names exceeding 255 chars | 0 |

After loading: **190,528** author rows and **289,500** authorship links,
covering **69,475 of 74,787 papers (92.9%)**. The shortfall is the 8.17% with
no resolvable original paper, which have no `retraction` row to resolve
through.

### Why the empty table was a correctness problem, not a missing nicety

The match-confidence formula (docs/06 §3.2) weights author overlap at 0.25.
With no authorship rows, `author_overlap` returned 0.0 for every candidate, so
the ceiling for any reference without a DOI was

```
0.55 x 1.0 (perfect title) + 0.25 x 0.0 + 0.20 x 1.0 (exact year) = 0.750
```

against the 0.820 threshold (DECISIONS.md M1). **The fuzzy branch of the
matching cascade was therefore unreachable** — only DOI-bearing references
could ever match. Confirmed end to end against the corpus: the same retracted
paper cited with and without its DOI gave `RETRACTED` at 100% and
`UNVERIFIABLE` at exactly 75%. After the backfill the DOI-less citation
matches at 100% via `fuzzy_title` in Vancouver, APA and IEEE styles alike.

A reference carrying a title and year but **no** author list still scores
0.750 and stays `UNVERIFIABLE`, which is the intended behaviour: with no
author evidence the system declines to assert.

### Unicode punctuation in names

Four non-ASCII characters appear in the `Author` column and must be folded
before storage, or one person becomes several authors who never match:

| Codepoint | Character | Appears in |
|-----------|-----------|------------|
| U+2010 | hyphen | `St‐Hilaire`, `Shu‐tong` |
| U+2011 | non-breaking hyphen | hyphenated given names |
| U+2019 | right single quote | `O’Brien` |
| U+00A0 | no-break space | between forename and surname |

NFKD does not solve this. It maps U+00A0 to a space and U+2011 to U+2010, but
leaves U+2010 and U+2019 untouched — so `fold_punctuation()` maps them
explicitly, on both the stored name and the reference being matched.

### Identity is name-level, not person-level

Migration 007 makes `display_name` unique, which conflates two researchers
publishing under the same name and splits one who publishes under two
spellings. Accepted deliberately: `author_overlap` compares **surname sets**,
so conflation does not change any score, and `orcid` / `openalex_id` remain
separately unique for when real identity is available. The honest reading of
the table is "distinct author names appearing in the corpus", which is also
why the overlap term is weighted 0.25 rather than more.

---

## 10.8 `Journal` and `Publisher` — measured after they were finally loaded

Both columns were inspected in §1.1 and then dropped by the ingester, exactly
as `Author` had been. Measured on the full CSV:

| Measure | Value |
|---------|-------|
| Rows with a non-empty `Journal` | **72,831 / 72,831 — 100%** |
| Rows with a non-empty `Publisher` | **72,831 / 72,831 — 100%** |
| Distinct journal names | **8,761** |
| Distinct publishers | **1,715** |
| Longest name | 455 chars (fits `VARCHAR(512)`) |
| Names containing a semicolon | **2** — so this column is NOT multi-valued |
| Names differing only by case | 5 pairs, all the same journal |

After loading: **8,754** venue rows, **69,766 of 74,787 papers (93.3%)**
linked — the same coverage authorship reached, limited by the same 8.17% with
no resolvable original paper.

`v_venue_risk`, a **graded** artefact (docs/10 §2.5), went from **1 row to
8,755**. It immediately surfaces the known mass-retraction venues: Journal of
Intelligent & Fuzzy Systems (1,608), PLoS One (1,577), and the whole Hindawi
stable — Journal of Healthcare Engineering, Computational and Mathematical
Methods in Medicine, Computational Intelligence and Neuroscience, BioMed
Research International.

### Venue kind, and why it decides whether DOAJ is asked

| Kind | Count | Share |
|------|-------|-------|
| journal | 8,033 | 91.7% |
| conference | 708 | 8.1% |
| book | 11 | 0.1% |
| repository | 9 | 0.1% |

DOAJ indexes open-access **journals**. It does not index conference
proceedings or preprint servers, so asking about one and recording the
inevitable "absent" would manufacture a flag that says nothing. Getting the
kind right is therefore worth 708 avoided false flags.

Detecting it from the name alone needed more than a keyword list, and the
rules were measured rather than guessed:

- **No left word boundary** on `conference`. `2010 2nd IEEE
  InternationalConference on Network Infrastructure` is real data and
  `\bconference\b` does not match it.
- **Abbreviations** matter: `2011 2nd Intl Conf on Artificial Intelligence`.
- **A four-digit year anywhere** is the strongest single signal. Of the 64
  names carrying a year that no other rule catches, **62 are conferences**.
  The two that are not are `Periodontology 2000` (a real Wiley journal) and
  `Der österreichische Ständestaat 1934-1938` (a book), and both are accepted
  as misclassified because **the two errors are not symmetric**: a conference
  mistaken for a journal produces a venue flag the data cannot support, while
  a journal mistaken for a conference only means DOAJ is not asked — no flag,
  no claim, just a gap in coverage. Same reasoning as the 0.820 match gate.
- **There is deliberately no `forum` rule.** `\bforum\b` matches 33 names of
  which only about three are conferences; Forum Mathematicum, Semigroup
  Forum, Computer Graphics Forum, Sociological Forum and JAMA Health Forum
  are all journals. The genuine "Forum on …" conferences all carry a year.

### Counting DOAJ results is not matching

Measured against the live API:

| Query | Results | Correct answer |
|-------|---------|----------------|
| `PLoS One` | 1, titled **PLoS ONE** | LISTED |
| `The Lancet` | **12**, none of them The Lancet — Lancet Regional Health, Lancet Primary Care… | NOT listed |

So `total > 0` would mark The Lancet as open-access-listed, and an exact
string comparison would mark PLoS One absent over a capitalisation. The client
requires one returned title to be **equivalent after normalisation**, reusing
the matcher's own comparison rather than inventing a second one.

### VENUE_FLAG still cannot fire, and DOAJ must not be wired to it

`sp_generate_report` raises `VENUE_FLAG` on `list_name = 'UGC_CARE'` with
status `NOT_LISTED` or `DELISTED`. UGC-CARE has no machine-readable feed and
was scoped out (§11), so nothing populates it and the verdict remains
unreachable outside the demo fixture.

**DOAJ absence is not a substitute**, and connecting it would be a serious
error rather than a shortcut. docs/03 §1.4 is explicit that presence in DOAJ
is "a positive legitimacy signal (not proof)" — it says nothing about
absence. The Lancet, Nature, Science, ACS Nano and almost every prestigious
subscription journal are absent from DOAJ. Flagging on that would put a
venue warning on a correctly-cited *Nature* paper.

A retraction-density signal off `v_venue_risk` is equally unusable: this
corpus contains **only** retracted papers, so `papers_held ≈ papers_retracted`
by construction and 1,608/1,608 is an artefact of the denominator, not a
finding about the journal.

So DOAJ is used as what it is — a positive corroborating signal, displayed on
the report where a venue has been checked — and `VENUE_FLAG` stays dependent
on a delisting source the project does not have.

---

## 11. Open items

| Item | Status |
|------|--------|
| Retraction Watch CSV inspected | **Done** — §1–§9 |
| OpenAlex sample payloads + budget math | **Done** — §10 |
| UGC-CARE list format (ISSN vs name-only) | **Deferred** — out of scope for solo v1 per `PLAN.md` §3; record as future work in the report |
| 10-reference ground-truth set | **Pending** — needs hand-verification against retraction notices |
| Crossref cross-check on the same 4 DOIs | **Pending** — low priority, waterfall stage 3 |

---

## 12. Summary — what this inspection changed

| Finding | Where it lands |
|---------|----------------|
| `RetractionNature` has exactly 4 values | `retraction.nature` becomes an `ENUM`, not free text |
| 162 `Reinstatement` rows exist | Reinstatement handling in the trigger is mandatory, not optional |
| 8.17% of retractions have no original DOI | Validates the `UNVERIFIABLE` verdict state with real numbers |
| `Reason` holds up to 17 semicolon-joined values, 112 distinct | Headline UNF→1NF normalisation case, data-driven |
| `Author` holds up to 88 values per row, 100% populated, 191,577 distinct | Second junction table — `author` + `authorship`, loaded in migration 007 |
| `author`/`authorship` shipped **empty**, capping non-DOI matches at 0.750 vs a 0.820 threshold | The fuzzy matching branch was unreachable; §10.7 |
| Four Unicode punctuation variants in names, which NFKD does not fold | `fold_punctuation()` on both stored and queried names |
| `Journal`/`Publisher` 100% populated, 8,761 journals — also dropped by the ingester | `venue` + `venue_listing` loaded; graded `v_venue_risk` went from 1 row to 8,755; §10.8 |
| 8.1% of venues are conferences, which DOAJ does not index | Venue-kind detection gates the lookup — 708 false venue flags avoided |
| A DOAJ title search returns 12 results for "The Lancet", none of them The Lancet | Equivalence on the normalised title, not a result count |
| DOAJ absence is not a legitimacy signal (Nature, Lancet, ACS Nano are all absent) | DOAJ stays positive-only; `VENUE_FLAG` still needs UGC-CARE |
| `Institution` reaches 3,968 chars | Must be `TEXT`, not `VARCHAR` |
| Dates are `M/D/YYYY H:MM`, US-ordered | Explicit `strptime` in ingest, store as `DATE` |
| Three different "missing DOI" spellings | `normalise_doi()` must map all three to `NULL` |
| **41% of works have zero `referenced_works`** | Chain analysis is sparse; UI must distinguish "none found" from "no data"; state as a limitation |
| Measured depth-3 cost is 3,810 credits, not ~8,000 | Budget is less tight than spec assumed; decisions unchanged |
| Batching confirmed at 5.0x saving | Client needs a credit-cost assertion test |
