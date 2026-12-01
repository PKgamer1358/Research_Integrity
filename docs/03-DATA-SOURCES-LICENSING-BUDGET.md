# 03 — Data Sources, Licensing, and API Budget

**Purpose:** every external dependency, what it costs, what the licence permits, and the hard
ceilings your architecture must respect. The budget maths in §4 is the single most important
section in this entire doc set for your traversal design — read it before designing the
citation walk.

> ⚠️ **Verified as of 2026-09-28.** Two of these limits changed recently (OpenAlex Feb 2026,
> Crossref Dec 2025). Re-verify before launch; assume they will tighten again, not loosen.

---

## 1. Source inventory

### 1.1 OpenAlex — primary source for retraction flags and the citation graph

| Property | Value |
|----------|-------|
| Base URL | `https://api.openalex.org` |
| **Auth** | **API key now REQUIRED** (since 2026-02-13). Free to obtain. Pass as `?api_key=YOUR_KEY` |
| Without a key | 100 credits/day — demo/testing only, then HTTP 409 |
| With free key | 100,000 credits/day |
| Per-second cap | Treat **10 req/s** as your ceiling (docs quote up to 100/s in places; do not push it) |
| **Billing model** | **Credit-based, not call-based** |
| Credit cost: singleton (`/works/W123`) | **1 credit** |
| Credit cost: list query (`/works?filter=…`) | **10 credits** |
| Credit cost: content endpoint (PDF/text) | 100 credits |
| Credit cost: vector search | 1,000 credits |
| Rate-limit visibility | `X-RateLimit-Remaining` response header; `/rate-limit` endpoint |
| **Licence** | **CC0** — public domain. Commercial use and redistribution permitted |
| Bulk option | Free full data snapshot (see §5) |

**Fields you care about on a Work object:**
- `is_retracted` (boolean) — your fast-path retraction flag
- `referenced_works` (array of OpenAlex IDs) — **this is your citation graph edge list**
- `ids.doi`, `ids.pmid`
- `primary_location.source` — venue name, ISSN, publisher
- `cited_by_count`, `cited_by_api_url`

**Batch fetch pattern (critical for budget — see §4):**
```
GET /works?filter=openalex_id:W123|W456|W789&per-page=50&api_key=KEY
```
Up to 50 IDs per call. Costs 10 credits total, not 10 per work. This is **5× cheaper per work**
than singleton lookups and 50× fewer HTTP requests.

### 1.2 Crossref — second opinion on retraction, DOI resolution, venue metadata

| Property | Value |
|----------|-------|
| Base URL | `https://api.crossref.org` |
| Auth | None required. Add `mailto=you@project.org` to join the **polite pool** |
| **Limits (changed 2025-12-01)** | |
| Public pool | 5 req/s single records · **1 req/s list queries** · **1 concurrent request** |
| Polite pool (with `mailto`) | 10 req/s single records · **3 req/s list queries** · **3 concurrent requests** |
| Licence | Crossref metadata freely reusable without a licence |
| Retraction Watch data within it | Freely reusable; **citation to the source is requested** — put an attribution line in your footer and report PDF |

**Concurrency is the binding constraint, not throughput.** Your worker pool must never have
more than **3 in-flight Crossref requests**. Configure this explicitly; don't rely on luck.

**Endpoints you need:**
- `GET /works/{doi}` — metadata; inspect `update-to[]` for `type: "retraction"`
- `GET /works?query.bibliographic={raw citation string}&rows=1` — resolve a reference string to a DOI (**list query — 1–3 req/s ceiling**)
- `GET /works?filter=update-type:retraction` — enumerate retractions (you won't need this if you mirror the CSV)

### 1.3 Retraction Watch CSV mirror — your authoritative local source

| Property | Value |
|----------|-------|
| Access | `git clone https://gitlab.com/crossref/retraction-watch-data` then `git pull` |
| Update cadence | Once per working day |
| Auth | None |
| Licence | Freely reusable; cite the source |
| Key fields | `RetractionDOI`, `OriginalPaperDOI`, `RetractionNature`, `Reason`, `RetractionDate`, `Journal`, `Publisher` |
| `RetractionNature` values | Retraction · Correction · Expression of concern · Reinstatement |

**This is your system of record.** Load it into MySQL `retraction`. Every user-facing
retraction verdict should be answerable from your own database without an external call. The
APIs are for enrichment and for papers you haven't seen before.

**Note `Reinstatement`:** a paper can be retracted and later reinstated. If you only check
"does a retraction row exist", you will report a reinstated paper as retracted. Handle this —
it's an easy correctness win and a good viva talking point.

### 1.4 DOAJ — open-access journal legitimacy signal

| Property | Value |
|----------|-------|
| Base URL | `https://doaj.org/api/v2` |
| Auth | None for search |
| Licence | **Journal and article metadata: CC0.** Commercial use permitted, no attribution required |
| Website content | CC BY-SA 4.0 — don't scrape site copy, use the API |
| Use | Journal present in DOAJ = positive legitimacy signal (not proof) |

### 1.5 Semantic Scholar — fallback for papers Crossref/OpenAlex miss

| Property | Value |
|----------|-------|
| Base URL | `https://api.semanticscholar.org/graph/v1` |
| Auth | Free API key on request |
| Without key | Shared throttled pool with all anonymous users — unusable in production |
| With key | ~1 request/second |
| Use | Title-based lookup for references with no resolvable DOI; `externalIds` sometimes recovers a DOI |

At 1 req/s this is a **fallback only**, never a primary path. Queue these separately.

### 1.6 UGC-CARE list — your differentiator, and your only manual source

| Property | Value |
|----------|-------|
| API | **None exists** |
| Access | Published list on the UGC-CARE site; download and parse |
| Cadence | Changes periodically with no change feed — you must re-check |
| Licence | Government-published list. Treat as reference data; attribute it; do not claim it as your own dataset |
| Risk | **May give journal names without ISSNs.** If so, matching to Crossref venues is a fuzzy-match problem with a real error rate |

**Action item (from `01` §C5–C6):** determine the actual format before designing `venue_listing`.
If there are no ISSNs, your UGC-CARE verdicts inherit a fuzzy-matching error rate, and you must
surface that as reduced confidence rather than a definitive answer.

### 1.7 Explicitly excluded

| Source | Why not |
|--------|---------|
| PubPeer | No practical free bulk API. Revisit later. |
| Google Scholar | No official API. Scraping violates ToS and gets you IP-banned. Do not. |
| Scopus / Web of Science | Paid, licence-restricted, redistribution prohibited. Out of budget and out of scope. |
| Beall's list (archived copies) | Unmaintained, contested, legally murky to redistribute. Mention in literature, don't ship as a data source. |

---

## 2. Licence summary — what you may ship in a commercial product

| Source | Licence | Commercial OK? | Attribution required? | Can you redistribute the data? |
|--------|---------|----------------|----------------------|-------------------------------|
| OpenAlex | CC0 | ✅ | No (courteous) | ✅ |
| Crossref metadata | Free reuse | ✅ | No | ✅ |
| Retraction Watch (via Crossref) | Free reuse | ✅ | **Requested — do it** | ✅ |
| DOAJ metadata | CC0 | ✅ | No | ✅ |
| Semantic Scholar | Check their terms per endpoint | Mostly, with limits | Yes | Restricted — don't bulk-redistribute |
| UGC-CARE | Government list | ✅ to reference | **Yes** | Don't present as your own dataset |

**Put an attribution block in the report footer and the site footer** naming Retraction Watch,
Crossref, OpenAlex, DOAJ, and UGC-CARE. It costs you one line of HTML, satisfies every
request above, and materially increases how much a researcher trusts your output.

---

## 3. What you cache locally vs. what you call live

| Data | Strategy | Refresh |
|------|----------|---------|
| Retraction records | **Full local mirror** in MySQL | Daily from CSV |
| UGC-CARE list | **Full local mirror** | Manual, monthly, with a staleness warning in the UI |
| DOAJ journal list | Local mirror of journal-level data | Monthly |
| Paper metadata (title/authors/venue/year) | Cache on first sight, keep forever | Never expires (bibliographic facts don't change) |
| `referenced_works` edges | **Cache permanently** in `citation` table | Never expires |
| `is_retracted` flag | Cache with TTL | 7 days — this one *does* change |
| DOI resolution for a reference string | Cache keyed on normalised string hash | 30 days |

**The single biggest performance and cost lever in this project is cache hit rate on the
citation graph.** Academic literature overlaps heavily: after a few hundred submissions, a
large fraction of any new paper's 2-hop neighbourhood is already in your database. Design for
this from day one — every node you fetch gets persisted, and you always check local before remote.

---

## 4. ⚠️ The credit budget — read before designing the traversal

### 4.1 The arithmetic

Assume an average of **40 references per paper** (measure your own field in `01` §C3 and redo
this with the real number).

| Depth | Nodes touched (naive, before dedup) | Realistic unique after dedup |
|-------|-------------------------------------|------------------------------|
| 1 | 40 | 40 |
| 2 | 1,600 | ~1,200 |
| 3 | 64,000 | ~35,000–45,000 |

Now price it against OpenAlex's free 100,000 credits/day:

| Strategy | Credits for ONE depth-3 submission | Submissions/day on free tier |
|----------|-----------------------------------|------------------------------|
| Singleton lookups (1 credit each) | ~40,000 | **~2** |
| Batched list queries (50 IDs / 10 credits) | ~8,000 | **~12** |
| Batched + pruned depth 3 (see §4.3) | ~500–1,500 | **~65–200** |
| Batched + pruned + warm cache | ~100–400 | **250–1,000** |

**Conclusion: unlimited depth-3 for every user is not affordable, at any level of optimisation,
on the free tier.** This is a design constraint, not a tuning problem.

### 4.2 Mandatory optimisations

1. **Always batch.** Never fetch works one at a time in a loop. 50 IDs per list query.
2. **Always dedupe before fetching.** Maintain a visited-set per job; the same famous paper
   appears dozens of times in a 3-hop neighbourhood.
3. **Always check local DB first.** A node already in `paper` + `citation` costs 0 credits.
4. **Persist everything you fetch.** Today's fetch is tomorrow's cache hit.
5. **Cap total nodes per job.** Hard ceiling (e.g. 5,000 unique nodes). On hitting it, return a
   partial result clearly labelled as partial — never silently truncate.

### 4.3 The pruning rule (this is the important design decision)

Do **not** expand every depth-2 node to depth 3. Expand a depth-2 node only if it is
*suspicious*:

```
expand_to_depth_3(node) IF:
    node.is_retracted                          → always expand
 OR node.venue flagged (predatory / not in CARE / not in DOAJ)
 OR node has ≥1 retracted reference at depth 1 (already known from cache)
 OR node.retraction_neighbour_count > threshold (from cached data)
```

Rationale you can defend in a viva: the Candal-Pedreira et al. (2024) finding is that
paper-mill and fraudulent papers *cluster* — they cite each other. So risk concentrates in
neighbourhoods that already show a signal. Expanding clean nodes with clean neighbourhoods
into depth 3 spends your entire budget to discover nothing. Pruning toward the signal is both
cheaper *and* better aligned with the actual literature finding your project is built on.

This turns "3-level checking" from a marketing claim into a defensible algorithm — and it is
a genuinely stronger novelty story than brute-force expansion.

### 4.4 Product consequences

- **Default depth = 2.** Fast, affordable, covers the majority of real risk.
- **Depth 3 = "Deep scan", explicit opt-in**, queued, with an honest "this may take a few
  minutes" message.
- **Per-user daily deep-scan quota.** See `11-TRAFFIC-CONTROL.md`.
- **Global daily credit guard**: when the day's consumed credits cross a threshold (say 80%),
  automatically stop accepting new deep scans and queue them for the next window. Never let one
  user's afternoon exhaust the shared budget.

---

## 5. The scale-up path (document it, don't build it yet)

When cache misses and credit limits become the binding constraint, the answer is the free
**OpenAlex data snapshot** (CC0, full database dump) rather than a paid API tier. Ingest a
*filtered subset* — e.g. only works in your users' fields, plus all known retracted works and
everything citing them — into your own MySQL/Postgres. Then depth-3 traversal is a local SQL
query costing zero credits.

This is a real, free, and architecturally clean answer to the budget problem. It's just too
large a job for v1. Mention it in your report's "future work" — it shows you understood the
constraint rather than ignoring it.

---

## 6. Failure-mode matrix for every upstream

Your app must have a defined behaviour for each of these. Nothing here should ever surface as
a generic 500.

| Upstream | Failure | Required behaviour |
|----------|---------|--------------------|
| OpenAlex | HTTP 409 (credits exhausted) | Pause the queue; mark job `DEFERRED`; notify user with honest ETA; alert admin |
| OpenAlex | 429 / 5xx | Exponential backoff with jitter, max 3 retries, then `DEFERRED` |
| OpenAlex | key invalid/revoked | Fail loudly to admin immediately — do not silently degrade to the 100-credit anonymous pool |
| Crossref | concurrency exceeded | Client-side semaphore of 3 must make this impossible. If it happens, it's your bug |
| Crossref | DOI not found (404) | Legitimate result → verdict `UNVERIFIABLE`, not an error |
| Semantic Scholar | throttled | Drop to background queue; never block a user-facing request on it |
| RW CSV | `git pull` fails | Serve existing mirror; **show a data-freshness banner if >7 days old**; alert admin |
| UGC-CARE | site changed/unreachable | Serve last known list; show staleness date in the report |
| Any | slow (>10 s) | Per-request timeout of 10 s. A hung upstream must never hold a worker |

**Design principle:** a degraded answer, honestly labelled, always beats a confident wrong
answer or a spinner that never resolves. Your entire product is a trust product; every failure
mode should fail toward honesty.
