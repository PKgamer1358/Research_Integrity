# DECISIONS.md — Locked Project Decisions

**This file is the single source of truth for every choice an agent must not make on its own.**
Pre-filled with the recommended answer from `01-PRE-BUILD-CHECKLIST.md`. Review each line as a
team, change what you disagree with, and record the date. The agent reads this file.

Last reviewed: 2026-09-29  ·  Reviewed by: Nishchith G A (solo)

---

## Product decisions

| ID | Decision | Value | Rationale / notes |
|----|----------|-------|-------------------|
| A1 | Default traversal depth | **2** | Depth 3 costs ~8,000 OpenAlex credits/submission even batched; 100k/day cap allows ~12 unpruned depth-3 runs |
| A1b | Deep scan max depth | **3, pruned, opt-in** | Pruning rule in `06` §4.2 |
| A2 | Verdict states | **7**: RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK, CLEAN, UNVERIFIABLE, NOT_APPLICABLE | NOT_APPLICABLE added for books/standards/websites (`15` §A3) |
| A2b | Severity order for primary verdict | RETRACTED > CONCERN > VENUE_FLAG > CHAIN_RISK > UNVERIFIABLE > NOT_APPLICABLE > CLEAN | `UNVERIFIABLE` deliberately outranks `CLEAN` |
| A3 | Store uploaded manuscript after processing? | **No.** Delete within 24 h, target < 60 s after extraction | Largest single risk reduction available to us |
| A4 | Anonymous use | **Allowed**: 3/day, 50 refs, depth ≤2, no deep scan | Zero friction to first value |
| A5 | Chain risk weights | **d1 = 1.00, d2 = 0.40, d3 = 0.15**, normalised by /3.0 | Geometric decay; calibrate against ground truth |
| A5b | Report risk weights | retracted 45, concern 20, venue 15, chain 15, unverifiable 5, clean 0, not_applicable 0 | Bands: 0–15 Low, 16–40 Moderate, 41–70 High, 71–100 Critical |
| A5c | **How per-reference penalties combine into one report score** — **SUPERSEDES the formula in `06` §5**, which is a weighted proportion (`45 × retracted/total + …`) and was rejected for exactly the dilution flaw described below: one retracted reference in a 300-entry bibliography scores 0.15/Low | **Base max + escalating bonus.** `escalating` = count of refs whose verdict ∈ {RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK}. `bonus` = 0 if escalating ≤ 1, else `min(55, 5 × (escalating − 1))`. `score = min(100, max_penalty + bonus)` | Decided 2026-10-02. Rejected *capped sum*: a clean 300-reference bibliography with a normal 20% unverifiable rate would score 100/Critical, a false alarm on a paper with nothing wrong, and it penalises long bibliographies structurally. Rejected *weighted average*: 1 retracted reference in 300 dilutes to ~0.15/Low, understating a real problem. Rejected *plain max*: insensitive to quantity — 1 and 12 retracted both score 45. **Core principle: UNVERIFIABLE and NOT_APPLICABLE never escalate, because RETRACTED is a factual claim about the paper whereas UNVERIFIABLE is a statement about our own data coverage. They must not feed the same accumulator.** |
| A6 | Extraction approach v1 | **PyMuPDF + regex**; GROBID deferred to v2 | GROBID needs 3–4 GB RAM |
| A7 | System of record for retractions | **Our MySQL `retraction` table**, seeded from the RW CSV mirror | Keeps us working when upstreams are down or budget is exhausted |
| A8 | Write to external services? | **No.** Read-only integrations | |
| A9 | Queue | **Redis + RQ** | Fewer concepts than Celery |
| A10 | Non-DOI references | Supported; resolve to `UNVERIFIABLE` without a confident match | Never `CLEAN` |
| A11 | Report retention | **12 months** | |
| A11b | Upload retention | **24 hours maximum** | |
| A12 | Multi-tenant / institution accounts in v1 | **No** | |

## Matching and thresholds

| ID | Decision | Value | Notes |
|----|----------|-------|-------|
| M1 | Match confidence threshold | **0.82** | Retune against ground truth; record measured FP/FN below. **The mechanism now exists:** `/admin/review-queue` records every confirm/reject in `match_review` with the confidence snapshotted, and the page renders a confirm rate per 0.1 band. Each decision is one labelled example, so the FP/FN rate at any candidate threshold becomes a query rather than a sentence to write. Still open because it needs review *work*, not more schema |
| M2 | Confidence formula | 0.55 × title_sim + 0.25 × author_overlap + 0.20 × year_proximity | DOI exact = 1.00 |
| M3 | Measured precision (retraction detection) | ______ | **Target 1.00** — fill in after `13` §2 |
| M4 | Measured recall | ______ | Fill in after ground-truth run |
| M5 | Measured unverifiable rate | ______ % | Track over time |

## Limits and quotas

| ID | Decision | Value |
|----|----------|-------|
| L1 | Max upload size | 10 MB |
| L2 | Max references per submission | 300 registered / 50 anonymous |
| L3 | Max PDF pages | 100 |
| L4 | Max unique nodes per job | 5,000 → then PARTIAL |
| L5 | Max job duration | 600 s → then PARTIAL |
| L6 | Registered submissions/day | 25 |
| L7 | Deep scans/day | 2 |
| L8 | NL queries/hour | 10 |
| L9 | Credit guard thresholds | 60% warn · 80% no new deep scans · 92% defer traversal · 98% pause intake |

## Security decisions

| ID | Decision | Value | Notes |
|----|----------|-------|-------|
| S1 | Password hashing | bcrypt, cost 12 | argon2id if the team prefers |
| S2 | Minimum password length | 12, no composition rules | |
| S3 | Malware scanning | Extension + magic-byte check only (ClamAV out of scope for solo v1) | If no ClamAV, record the fallback honestly (`12` §4) |
| S3b | What the ClamAV fallback actually is | **Built, per `12` §4:** strict magic-byte validation (extension allowlist, declared-MIME agreement, real signature check, NUL-byte test for text) + PDF structure check (opens, not encrypted, ≤100 pages) + extraction in a subprocess with a 30 s timeout + **the file is deleted in a `finally` block as soon as extraction returns**, so nothing is stored beyond extraction. `scripts/purge_quarantine.py` is the daily backstop for a process killed mid-request | Add ClamAV if uploads are ever accepted from outside the institution |
| S3c | `python-magic` vs a hand-written signature check | **Hand-written.** `12` §4 names python-magic, but it binds libmagic and on Windows the import succeeds while the DLL is absent — the check would be silently unavailable on the demo machine. Four allowed formats: one fixed 5-byte signature, three plain text. That is a byte comparison, not the behavioural heuristic `12` §4 warns against | If the deployment target becomes Linux-only |
| S4 | MFA in v1 | No | Required before institutional accounts |
| S5 | Minimum age / children's data | **Terms state 18+; we collect no date of birth** | DPDP verifiable-parental-consent avoidance (`12` §7.3) |
| S6 | Third-party analytics | **None.** Self-hosted counters only | Avoids consent complexity |
| S7 | Public ID format | ULID | Never sequential integers |

## Legal / positioning

| ID | Decision | Value |
|----|----------|-------|
| G1 | Never use the words "predatory", "fraudulent", or "misconduct" as our own claim | Confirmed |
| G2 | UGC non-affiliation disclaimer published on `/data-sources` and in report footers | Confirmed |
| G3 | Attribution block naming Retraction Watch, Crossref, OpenAlex, DOAJ, UGC-CARE | Confirmed |
| G4 | Public "risky journal" rankings | **Never** |
| G5 | Error-report link on every result card | Confirmed |
| G6 | Code licence | MIT | Decide before making the repo public |
| G7 | Product name for the SaaS | Research Integrity Checker (RIC) — keep working name for now | Check collision with existing tools first (`15` §C5) |

## Academic

| ID | Decision | Value |
|----|----------|-------|
| E1 | Narrowed novelty claim wording approved by faculty | ______ (date) |
| E2 | Commercial prior art added to literature survey | ______ (date) |
| E3 | AI-assistance disclosure requirement confirmed with faculty guide | ______ (date) |
| E4 | Method version at submission | v1 |

## Open questions (resolve before the phase that needs them)

| Question | Needed by | Owner | Answer |
|----------|-----------|-------|--------|
| Does the UGC-CARE list include ISSNs, or names only? | Phase 1 | | |
| Average `referenced_works` count in our field? | Phase 1 (budget) | | |
| ClamAV feasible within our memory budget? | Phase 1 | | |
| Which 30 references form the ground-truth set? | Phase 0 | | |
