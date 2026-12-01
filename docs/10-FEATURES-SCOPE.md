# 10 — Feature Scope and Cut Lines

**Purpose:** a ranked, explicit feature list with hard cut lines. The failure mode this file
exists to prevent: three people, a coding agent that says yes to everything, and a half-working
version of fifteen features instead of a working version of six.

**The rule:** nothing from a later tier starts until every item in the current tier is *done* —
meaning built, tested against the ground-truth set, and demoable without apology.

---

## Tier 0 — Walking skeleton (prove the pipeline end to end)

Goal: one hard-coded reference goes in, one correct verdict comes out. No UI polish, no auth.
This tier exists to de-risk everything else; if the pipeline can't work for one reference, it
can't work for 300.

| # | Feature | Done when |
|---|---------|-----------|
| 0.1 | Schema created via migrations | `001_init.sql` runs clean on an empty DB |
| 0.2 | Retraction Watch CSV → MySQL ingest | Row count matches the CSV; re-running doesn't duplicate |
| 0.3 | Single-reference DOI check (waterfall, all 3 sources) | Known retracted DOI returns `RETRACTED`; known clean returns `CLEAN` |
| 0.4 | Flask app with one POST endpoint returning JSON | `curl` returns a verdict |
| 0.5 | Hand-built 8-node citation graph fixture | Inserted and queryable |
| 0.6 | Recursive CTE producing hand-verified counts | Output matches the number you computed on paper |

**Gate:** you cannot start Tier 1 until 0.6 passes. This is the single most important gate in
the project — it's also your highest-value graded artefact.

---

## Tier 1 — MVP (the thing you could actually show someone)

| # | Feature | Priority | Notes |
|---|---------|----------|-------|
| 1.1 | Paste references (plain text) | P0 | Simpler than PDF; do it first |
| 1.2 | PDF upload + PyMuPDF extraction | P0 | With all `12`§4 validation |
| 1.3 | Reference splitting + DOI regex | P0 | Trailing-punctuation handling included |
| 1.4 | Crossref bibliographic resolution for DOI-less refs | P0 | Respect 3 req/s, 3 concurrent |
| 1.5 | Fuzzy match + confidence scoring | P0 | Threshold from `06` §3.2 |
| 1.6 | Retraction waterfall, all 3 sources, disagreement recorded | P0 | |
| 1.7 | Venue check: UGC-CARE + DOAJ | P0 | **Your differentiator — don't defer it** |
| 1.8 | Depth-2 citation traversal, batched | P0 | Batching mandatory, not an optimisation |
| 1.9 | Six-verdict model implemented exactly | P0 | Including `UNVERIFIABLE` never rendering as clean |
| 1.10 | Async job queue (RQ) + status polling | P0 | |
| 1.11 | Report page with triage bar and cards | P0 | |
| 1.12 | `sp_generate_report` in a transaction | P0 | **Graded** |
| 1.13 | `trg_after_insert_retraction` | P0 | **Graded** |
| 1.14 | `v_user_reports` view | P0 | **Graded** |
| 1.15 | Auth: register, verify, login, reset | P0 | |
| 1.16 | GRANT/REVOKE roles, app connects as `ric_web` | P0 | **Graded** |
| 1.17 | Rate limiting (per IP + per user) | P0 | See `11` |
| 1.18 | Upload validation + malware scan | P0 | See `12` §4 |
| 1.19 | Daily RW ingest as a scheduled job | P0 | |
| 1.20 | Data-freshness display + staleness banner | P0 | Cheap; disproportionate trust value |
| 1.21 | Landing page + `/how-it-works` + `/data-sources` | P0 | `/how-it-works` is a trust asset, not filler |
| 1.22 | Audit log + access trigger | P1 | **Graded** |
| 1.23 | PDF export | P1 | What supervisors actually use |
| 1.24 | Privacy notice + terms | P0 | Required before any real user touches it |
| 1.25 | Account data export + delete | P0 | DPDP; painful to retrofit |

**Gate for "MVP complete":** run your 30-reference ground-truth set (`13` §2) and record
precision/recall for retraction detection. If you can't state those two numbers, the MVP isn't done.

---

## Tier 2 — Course-project completion (everything graded, working, demoable)

| # | Feature | Notes |
|---|---------|-------|
| 2.1 | NL→SQL query console with parameterised dynamic SQL | **Graded.** Read-only connection |
| 2.2 | Displayed SQL + parameters shown separately | **Graded** — the visible proof of parameterisation |
| 2.3 | `sp_ingest_paper`, `sp_recompute_report_risk` | **Graded** — 3 procedures total |
| 2.4 | `trg_before_insert_report_item` guard | **Graded** — enforces the no-false-clean rule in the DB |
| 2.5 | `v_report_summary`, `v_venue_risk` | **Graded** |
| 2.6 | `EXPLAIN` evidence before/after the citation index | **Graded** — measured, not asserted |
| 2.7 | Depth-3 pruned traversal + deep-scan opt-in | Your novelty claim, implemented |
| 2.8 | Chain-risk scoring with documented weights | |
| 2.9 | Chain visualisation (static SVG + table fallback) | |
| 2.10 | Low-confidence review queue (admin) | Honest handling of matching's real error rate |
| 2.11 | Credit guard + `DEFERRED` handling | Prevents one user exhausting the day |
| 2.12 | Full normalisation write-up (FDs, UNF→3NF per table) | **Graded** |
| 2.13 | Demo script rehearsed end to end | Including live trigger firing and a forced rollback |

**Gate:** each of the three of you can explain your own graded artefacts without notes (`02` §6).

---

## Tier 3 — Product hardening (only after Tier 2 is signed off)

| # | Feature | Notes |
|---|---------|-------|
| 3.1 | Retraction alerts email loop | The retention mechanism from `09` §6 |
| 3.2 | Report history / versioning | Never silently mutate a report |
| 3.3 | Annotated reference-list export | Highest-value export; almost nobody offers it |
| 3.4 | BibTeX / RIS input | |
| 3.5 | Hijacked/clone-journal detection (ISSN vs name mismatch against CARE) | Real current problem; strengthens the India angle |
| 3.6 | `Reinstatement` handling | Correctness win; shows you read the data |
| 3.7 | Sentry + admin health page | |
| 3.8 | Dark mode | |
| 3.9 | GROBID upgrade for extraction | Needs 3–4 GB RAM — see `14` |
| 3.10 | Backups tested by restoring | Untested backups aren't backups |

---

## Tier 4 — SaaS only (irrelevant to your grade; do not start before Tier 3)

| # | Feature | Notes |
|---|---------|-------|
| 4.1 | Institution accounts + tenant isolation | Real data-isolation work, not a role column |
| 4.2 | Word add-in or browser extension | Competes directly with Zotero/EndNote's built-in retraction flagging — weak wedge |
| 4.3 | Public API with keys | |
| 4.4 | Billing | |
| 4.5 | SSO/SAML | Only when an institution asks |
| 4.6 | OpenAlex snapshot ingest for local depth-3 | The real answer to the credit ceiling (`03` §5) |

---

## Explicitly cut (and why)

| Idea | Why not |
|------|---------|
| **LLM-based claim verification** ("does this citation support the sentence?") | Different project. Turns a deterministic trust tool into one that can hallucinate. It's also what RefGuard already does, and it would make an examiner ask whether this is a DBMS project |
| **AI-written explanations of verdicts** | Explanations must be deterministic and auditable. Template them from the numbers |
| **Predicting future retractions** | Interesting research, unshippable claim. You would be accusing living authors based on a model |
| **Scraping Google Scholar** | ToS violation, IP bans, fragile |
| Scopus/WoS integration | Paid, redistribution-restricted |
| Full-page motion graphics | `08` §7 |
| Mobile app | The web app is responsive; a native app adds two platforms of work for nothing |
| Real-time collaborative editing | No |
| Blockchain anything | No |
| Social features / public leaderboards of "risky journals" | Defamation exposure. You'd be publishing accusations about named venues from fuzzy-matched data |

That last one deserves emphasis: the moment you publish a ranked public list of "predatory
journals" derived from your own matching, you own every error in it, and named journals have
both motive and means to complain. Report venue-listing facts to the individual user; don't
publish league tables.

---

## Anti-scope: things that look like features but are actually correctness work

Do not let these get traded away as "nice to have". They are what makes the product truthful:

1. The `UNVERIFIABLE` state rendering honestly (never green)
2. Data-freshness banners
3. Source-disagreement display
4. `PARTIAL` report labelling
5. The "this does not mean the paper is bad" copy on unverified cards
6. Trailing-punctuation DOI handling
7. Dedup by shallowest depth in the CTE
8. `Reinstatement` handling

Every one is small. Every one is the difference between a tool a researcher trusts and one they
try once.

---

## Sequencing across three people

| Wave | Nishchith | Prajwal | Pranav |
|------|-----------|---------|--------|
| **Tier 0** | Schema + migrations + RW ingest | Citation fixture + recursive CTE | Flask skeleton + single-DOI endpoint |
| **Tier 1a** | Paper/venue upserts, DOAJ + UGC-CARE mirrors | Waterfall + verdict resolution | PDF extraction + reference splitting |
| **Tier 1b** | Auth, roles, GRANT/REVOKE, audit | Depth-2 traversal + batching | Matching + confidence + review flags |
| **Tier 1c** | Scheduled ingest, freshness surfacing | `sp_generate_report` + transaction + trigger | Report UI + triage + cards |
| **Tier 2** | Views, EXPLAIN evidence, normalisation write-up | Depth-3 pruning + chain scoring | NL→SQL console + chain visualisation |
| **Tier 3** | Backups, ops, alerts pipeline | Report versioning | Exports, dark mode, landing polish |

**Integration rule:** merge to `main` at the end of every wave, and run the ground-truth suite on
`main` after each merge. Three people integrating once at the end is how projects die in week 12.
