# PLAN.md — Research Integrity Checker (RIC) — Solo Build Roadmap

**Owner:** Nishchith G A (solo)
**Institution:** RV College of Engineering — CSE — DBMS Laboratory
**Repo:** local, main branch — set up remote later if needed
**Timeline:** 2026-09-29 (start) → ~2026-10-31 (final submission)
**Weeks in hand:** 5 (this one + 4)
**Working budget:** 6–8 hrs/day × 6 days ≈ 36–48 hrs/week ≈ 180–220 total hours
**Weekly cadence:** faculty progress update every Monday

---

## Table of contents

1. [Non-negotiables](#1-non-negotiables)
2. [Success criteria at submission](#2-success-criteria-at-submission)
3. [Solo scope table (what's in, what's cut, what's stretch)](#3-solo-scope-table)
4. [The 5-week plan](#4-the-5-week-plan)
   - [Week 1 — Backend prep + schema + RW ingest](#week-1-backend-prep--schema--rw-ingest)
   - [Week 2 — DOI end-to-end pipeline + recursive CTE](#week-2-doi-end-to-end-pipeline--recursive-cte)
   - [Week 3 — All 7 graded SQL artefacts](#week-3-all-7-graded-sql-artefacts)
   - [Week 4 — NL→SQL console + minimal frontend + demo mode](#week-4-nlsql-console--minimal-frontend--demo-mode)
   - [Week 5 — Report writing + viva rehearsal + slack](#week-5-report-writing--viva-rehearsal--slack)
5. [The 7 graded artefacts — pinned checklist](#5-the-7-graded-artefacts-pinned-checklist)
6. [Human-only tasks — pinned checklist](#6-human-only-tasks-pinned-checklist)
7. [Documentation reference index](#7-documentation-reference-index)
8. [Daily working habits](#8-daily-working-habits)
9. [Emergency scope-cut plan (if you fall behind)](#9-emergency-scope-cut-plan)
10. [Weekly review template (for faculty updates)](#10-weekly-review-template)
11. [Viva preparation checklist](#11-viva-preparation-checklist)
12. [Next step right now](#12-next-step-right-now)

---

## 1. Non-negotiables

Read once, obey always. These are from `docs/00-INDEX.md`.

1. **Never render CLEAN for something we could not verify.** The 7-state verdict model (RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK, CLEAN, UNVERIFIABLE, NOT_APPLICABLE) is sacred.
2. **Default traversal depth is 2.** Depth 3 is opt-in "Deep scan" only — solo build cuts deep scan.
3. **Retraction facts live in your MySQL `retraction` table**, seeded from the Retraction Watch CSV mirror. Not fetched live per request.
4. **The upload endpoint is the highest-risk code.** Solo build defers file uploads; MVP accepts pasted references only.
5. **Retraction data goes stale.** Data freshness is a first-class feature — show the ingest timestamp on every report.

Plus solo-specific rules:

6. **SQL discipline.** Every value is a bound parameter. Never `f"SELECT ... {x}"`, `%s % (x,)`, or `.format()`. Identifiers in the NL→SQL module come only from a hard-coded allowlist dict.
7. **Layering.** `web/` no SQL/HTTP; `services/` no SQL/HTTP; `repositories/` only SQL; `clients/` only HTTP. Violating this is a defect even when the code works.
8. **Ship one thing per commit, with tests.** Small commits are what save you when a viva-week bug bisects.

---

## 2. Success criteria at submission

By 2026-10-31 you have all of these:

- [ ] `docker compose up` gives a working MySQL + MongoDB + Redis stack
- [ ] `pytest` passes with a coverage report
- [ ] Schema loaded with 14 entities, all FKs in place, 3NF proved on paper
- [ ] All 7 graded SQL artefacts exist and each has a passing test
- [ ] Recursive CTE returns the exact hand-computed numbers for the 8-node fixture graph
- [ ] Retraction Watch CSV ingested — MySQL has ~55k real retraction rows
- [ ] End-to-end DOI check: paste a real retracted DOI, get RETRACTED verdict
- [ ] Minimal web UI: paste-references page + report page, both usable
- [ ] NL→SQL console: injection payload set defeated, SQL and params rendered separately
- [ ] Demo mode: works end-to-end with NO network calls
- [ ] Project report (~15–25 pages) written and printed
- [ ] Viva rehearsed — you can explain every artefact without notes

---

## 3. Solo scope table

**Golden rule:** graded artefacts first, product polish never.

| Feature | Status | Why |
|---------|--------|-----|
| Full schema (14 entities, 3NF) | **IN** | Graded |
| Recursive CTE for citation walk | **IN** | Graded — flagship artefact |
| ≥2 stored procedures | **IN** | Graded |
| ≥2 triggers | **IN** | Graded |
| ≥1 view | **IN** | Graded |
| Transaction with rollback | **IN** | Graded |
| GRANT/REVOKE roles | **IN** | Graded |
| Dynamic SQL (NL→SQL console) | **IN** | Graded |
| Retraction Watch ingest | **IN** | Populates the graded table with real data |
| OpenAlex + Crossref clients (basic) | **IN** | Proves external integration works |
| Verdict waterfall (local → OpenAlex → Crossref) | **IN** | Uses the graded artefacts |
| Minimal frontend (2 pages, Jinja2) | **IN** | Needed for a viva demo |
| Demo mode (seeded data, no network) | **IN** | Viva safety net |
| PDF extraction | **STRETCH** | Time-sink; accept pasted references only in MVP |
| Full auth (register, verify, reset) | **CUT** | One hard-coded demo user is enough for viva |
| Rate limiting / quota enforcement | **CUT** | Not graded, not viva-visible |
| Deep scan (depth 3, pruning) | **CUT** | Depth 2 is enough for the graded CTE |
| UGC-CARE fuzzy matching | **CUT** | Fuzzy matching is a research problem; note it as future work |
| Chain-risk scoring formula tuning | **MINIMAL** | Basic formula, no calibration |
| Deployment (prod Docker, Nginx, TLS) | **CUT** | Local demo is fine for viva |
| Retention jobs, audit log, admin pages | **CUT** | Not graded |
| Dark mode, accessibility polish, motion | **CUT** | Not graded |
| Email verification, password reset | **CUT** | Falls out of auth cut |
| Semantic Scholar client | **STRETCH** | Only if time in W2 |

---

## 4. The 5-week plan

Each week has (a) a one-line goal, (b) day-by-day tasks, (c) end-of-week deliverable, (d) faculty-review script.

---

### Week 1: Backend prep + schema + RW ingest
**Dates:** 2026-09-29 → 2026-10-05
**Goal:** Have a live MySQL with the full schema and ~55k real retraction rows loaded, plus the paperwork (ER diagram, FD list, DECISIONS.md) done.

| Day | Date | Tasks | Est. hrs |
|-----|------|-------|---------|
| Mon | 09-29 | Fill DECISIONS.md (solo defaults). Register OpenAlex + Crossref accounts. Clone RW CSV mirror. Start ER diagram (5 core tables). | 5–6 |
| Tue | 09-30 | Data-inspection notes (RW row count, distinct RetractionNature, 3 OpenAlex JSONs). Finish ER for remaining 9 tables. | 6–7 |
| Wed | 10-01 | FD list + UNF→1NF→2NF→3NF for 5 core tables (`paper`, `retraction`, `submission`, `reference`, `citation`). Book faculty meeting. | 6–7 |
| Thu | 10-02 | **Chunk 3 pt 1** — schema migration `001_init.sql` written and running on fresh MySQL. | 6–7 |
| Fri | 10-03 | **Chunk 3 pt 2** — Python migration runner + `schema_migrations` table + idempotency test. | 6–7 |
| Sat | 10-04 | **Chunks 4–5** — `normalise_doi()` utility + tests; Retraction Watch CSV ingest + idempotency test. | 6–7 |
| Sun | 10-05 | Buffer / rest / write W1 faculty update. | 3–4 |

**End-of-week deliverable:**
- Live MySQL container with the full schema and Retraction Watch data loaded
- ER diagram (`docs/design/er-diagram.png`)
- FD + normalisation write-up (`docs/design/normalisation.pdf`) — scanned handwriting is fine
- `DECISIONS.md` fully filled
- Two new commits: "Schema migration + runner" and "DOI utils + RW ingest"

**Faculty review script (5 min):**
> "This week I locked the schema. Here's the ER diagram with 14 entities. Here's the normalisation proof for the 5 core tables. I loaded ~55k real Retraction Watch records into MySQL. I have a DOI normaliser and the RW ingest, both with passing idempotency tests. Next week I connect the upstream APIs and get an end-to-end DOI check working."

---

### Week 2: DOI end-to-end pipeline + recursive CTE
**Dates:** 2026-10-06 → 2026-10-12
**Goal:** Given a real DOI, the system returns a verdict end-to-end. The recursive CTE returns the hand-computed numbers on the 8-node fixture. This is the biggest technical milestone of the project.

| Day | Date | Tasks | Est. hrs |
|-----|------|-------|---------|
| Mon | 10-06 | **Chunk 6 pt 1** — OpenAlex client: rate limiter (Redis-backed), retries, credit accounting, `get_works_batch(ids)` for 50 IDs/call. Tests. | 6–7 |
| Tue | 10-07 | **Chunk 6 pt 2** — Crossref client: polite pool `mailto=`, list query for reference matching, retries. Tests. | 6–7 |
| Wed | 10-08 | **Chunk 7** — `integrity/waterfall.py`: local RW mirror → OpenAlex → Crossref, per-source answers recorded, disagreement flag. Tests. | 6–7 |
| Thu | 10-09 | **Chunk 8** — Recursive CTE in `repositories/citation_repo.py`, parameterised depth, docstring explaining every line. | 6–7 |
| Fri | 10-10 | **Chunk 9** — Seed the 8-node fixture graph (docs/13 §3), write the hand-computed-numbers test. This one test is worth 100 generated ones (docs/02 §3). | 6–7 |
| Sat | 10-11 | **Chunk 10** — Flask blueprint + route `POST /api/internal/check-doi` — wires it all together for ONE reference end-to-end. | 6–7 |
| Sun | 10-12 | Buffer + W2 faculty update. | 3–4 |

**End-of-week deliverable:**
- End-to-end DOI check works. Try a known retracted DOI like `10.1038/nature04227` (STAP cells) → verdict RETRACTED
- Try a known clean DOI → verdict CLEAN
- Try `10.5555/nonexistent.doi.here` → verdict UNVERIFIABLE (never CLEAN)
- Recursive CTE returns exact expected numbers on the 8-node fixture

**Faculty review script (5 min):**
> "This week the pipeline came online. I show them: pass this real retracted DOI to the endpoint, it queries the retraction table, the OpenAlex API, and Crossref, records what each said, and returns RETRACTED with the reasons. I also show the recursive CTE running the hand-built citation graph and returning the numbers I calculated on paper. Next week is the graded SQL layer — stored procedures, triggers, views, and roles."

---

### Week 3: All 7 graded SQL artefacts
**Dates:** 2026-10-13 → 2026-10-19
**Goal:** Every graded SQL artefact exists in the DB, has a passing integration test, and you can explain each one line by line. This is the week that decides your grade.

| Day | Date | Tasks | Est. hrs |
|-----|------|-------|---------|
| Mon | 10-13 | **`sp_generate_report`** — one transaction with EXIT HANDLER, ROLLBACK, RESIGNAL. Orchestrates retraction verdicts + venue verdicts + chain risk + report summary. Test with forced-error rollback. | 7–8 |
| Tue | 10-14 | **`sp_ingest_paper`** — idempotent upsert of paper + venue + authors. **`sp_recompute_report_risk`**. Tests for both. | 7–8 |
| Wed | 10-15 | Trigger **`trg_after_insert_retraction`** — flips `paper.is_retracted`, handles Reinstatement, marks affected reports `needs_recompute`, writes audit_log. Test the reinstatement flip-back. | 6–7 |
| Thu | 10-16 | Triggers **`trg_audit_report_access`** and **`trg_before_insert_report_item`** (rejects CLEAN with NULL confidence — the DB-level no-false-clean guarantee). Tests. | 6–7 |
| Fri | 10-17 | Views: **`v_user_reports`** (owner-scoped), **`v_report_summary`**, **`v_venue_risk`**. Test that `v_user_reports` does not leak user B's rows to user A. | 5–6 |
| Sat | 10-18 | Roles + grants: `ric_app` and `ric_reader` per docs/05 §11. Test that `ric_app` cannot DROP, `ric_reader` cannot INSERT. Capture EXPLAIN for the recursive CTE with and without `idx_citation_cited` on a 50k-row seeded dataset. Save both plans to `docs/evidence/explain-citation-cte.md`. | 6–7 |
| Sun | 10-19 | Buffer + W3 faculty update. **Write a one-paragraph explanation for each graded artefact** (viva prep). | 4–5 |

**End-of-week deliverable:**
- Every graded artefact runs, is tested, and has a written one-paragraph explanation
- EXPLAIN evidence file with real timings
- All tests green

**Faculty review script (5–7 min — the important one):**
> "This week I built the entire graded database layer. I'll demo each artefact: [show sp_generate_report running inside a transaction, force an error, show zero partial rows]. [Show trg_after_insert_retraction flipping a paper's flag when I INSERT a retraction row.] [Show trg_before_insert_report_item rejecting a low-confidence CLEAN insert.] [Show v_user_reports blocking user B's rows.] [Show ric_reader failing on INSERT.] Recursive CTE runs on 50k rows in [X ms] with the index vs [Y ms] without. Next week I build the dynamic-SQL console — that's the last graded artefact — plus a minimal web UI so the whole thing is demoable."

---

### Week 4: NL→SQL console + minimal frontend + demo mode
**Dates:** 2026-10-20 → 2026-10-26
**Goal:** Full local demo. Type a natural-language query, see parameterised SQL and results. Paste references on a web page, see a report. Demo mode works with no network.

| Day | Date | Tasks | Est. hrs |
|-----|------|-------|---------|
| Mon | 10-20 | NL→SQL rule-based parser (no LLM). Hard-coded `ALLOWED_COLUMNS` and `ALLOWED_OPS`. Bound parameters for every value. Enforced LIMIT. | 7–8 |
| Tue | 10-21 | NL→SQL wired to a **separate read-only `ric_reader` connection**. `POST /api/query` returns `sql` and `parameters` as separate fields. Injection payload test suite. | 6–7 |
| Wed | 10-22 | Frontend page 1: paste-references form + submit button. Server-rendered Jinja2. No React. | 5–6 |
| Thu | 10-23 | Frontend page 2: report view — one card per reference with verdict chip (colour + icon + text), source-attribution footer, data-freshness timestamp. | 6–7 |
| Fri | 10-24 | Frontend page 3: NL→SQL console UI — shows SQL and params rendered separately. Include example queries to demo. | 5–6 |
| Sat | 10-25 | **DEMO MODE:** `DEMO_MODE=true` env flag replaces upstream API clients with fixtures. Seed ~200 papers, known citations, known retractions, 3 pre-built submissions. `make demo` command that goes from empty to ready. | 6–7 |
| Sun | 10-26 | Buffer + W4 faculty update. Full end-to-end test with demo mode on. | 4–5 |

**End-of-week deliverable:**
- User can paste references, see a report, in the browser, with no internet
- NL→SQL console demos the dynamic SQL layer live
- Injection payload set passes with no schema change
- `make demo` reliably resets the DB and runs the full flow

**Faculty review script (5 min):**
> "This is the whole product working end-to-end. [Paste 5 references, submit, watch the pipeline run, see the report.] [Open the NL→SQL console, type "papers retracted in 2023", show the generated SQL with bound parameters, show the results, then try injecting `'; DROP TABLE paper; --` and show it's parameterised and safe.] All of this runs with DEMO_MODE=true — no network. Next week I write the report and rehearse the viva."

---

### Week 5: Report writing + viva rehearsal + slack
**Dates:** 2026-10-27 → 2026-10-31
**Goal:** Submission-ready package. Report written. Viva rehearsed. One day of slack for the unexpected.

| Day | Date | Tasks | Est. hrs |
|-----|------|-------|---------|
| Mon | 10-27 | Fix any bugs found during W4 demo runs. Run the full test suite. Freeze features. | 4–6 |
| Tue | 10-28 | Write the project report — sections: abstract, problem statement, literature survey (**include commercial prior art from docs/01 §E6**), architecture, ER diagram + normalisation proof, artefact walk-through (one page each), testing methodology, results, limitations, future work, references. | 8 |
| Wed | 10-29 | Report proof-reading. Prepare viva slides / walkthrough script. Print artefact one-page explanations. | 6 |
| Thu | 10-30 | **Viva rehearsal** — explain every graded artefact out loud, no notes. Rehearse the injection-payload demo. Rehearse the recursive-CTE explanation on the 8-node graph. Time yourself. | 5 |
| Fri | 10-31 | **Slack day / final submission.** Package everything: code, report, presentation, README with run instructions. | 4–5 |

**End-of-week deliverable:**
- Submitted project package
- Printed report + slides
- You can defend every line of every artefact

**Faculty review script (final viva — 15–20 min):**
- Live demo of end-to-end submission
- Walk through each of the 7 graded artefacts
- Show the recursive CTE and explain every line
- Demo the injection-payload defence
- Field questions (see viva prep in §11)

---

## 5. The 7 graded artefacts — pinned checklist

Print this and tick as each lands. Every one needs a **passing test** and a **one-paragraph written explanation**.

- [ ] **Recursive CTE** — `WITH RECURSIVE` citation walk with parameterised depth (`repositories/citation_repo.py`)
- [ ] **Stored procedure 1** — `sp_generate_report` (one transaction, EXIT HANDLER, ROLLBACK, RESIGNAL)
- [ ] **Stored procedure 2** — `sp_ingest_paper` (idempotent upsert) — bonus: `sp_recompute_report_risk`
- [ ] **Trigger 1** — `trg_after_insert_retraction` (flips `is_retracted`, handles Reinstatement, marks reports stale, writes audit_log)
- [ ] **Trigger 2** — `trg_before_insert_report_item` (rejects CLEAN with NULL/low confidence — the DB-level no-false-clean guarantee)
- [ ] **View** — `v_user_reports` (owner-scoped; must not leak user B's rows to user A) — bonus: `v_report_summary`, `v_venue_risk`
- [ ] **Transaction with rollback** — inside `sp_generate_report`, forced-error test asserts zero partial rows
- [ ] **GRANT/REVOKE** — `ric_app` role (no DDL), `ric_reader` role (SELECT only), tested to fail on the wrong operation
- [ ] **Dynamic SQL** — NL→SQL console with allowlisted identifiers + bound values + separate read-only connection

---

## 6. Human-only tasks — pinned checklist

These are things I (Claude) cannot do for you. Work through them as they come up.

**Accounts and credentials:**
- [ ] OpenAlex API key registered (project email)
- [ ] Crossref polite-pool email chosen and noted
- [ ] Semantic Scholar API key (stretch — only if time)
- [ ] GitHub private repo (optional — local git is enough for solo)
- [ ] `.env` filled on your laptop (never in git)

**Data acquisition and inspection:**
- [ ] Retraction Watch CSV cloned to `data/retraction-watch-data/`
- [ ] RW row count + distinct RetractionNature written to `docs/design/data-inspection.md`
- [ ] 3 OpenAlex JSON payloads inspected (`is_retracted`, `referenced_works` length)
- [ ] 10-reference ground-truth CSV committed to `docs/design/ground-truth-v1.csv`

**Course-grading paperwork:**
- [ ] ER diagram (`docs/design/er-diagram.png` + `.drawio` source)
- [ ] FD list + UNF→1NF→2NF→3NF proof (`docs/design/normalisation.pdf`)
- [ ] SQL vs NoSQL split justification (1 page, `docs/design/sql-vs-nosql.md`)
- [ ] Faculty sign-off on narrowed novelty claim (record date in DECISIONS.md E1)
- [ ] Commercial prior art added to literature survey (DECISIONS.md E2)
- [ ] AI-assistance disclosure confirmed with faculty (DECISIONS.md E3)

**Judgement-only calls:**
- [ ] Risk-score weights (A5, A5b) — accept the defaults unless viva prep says otherwise
- [ ] Match confidence threshold (M1 = 0.82) — retune after running the ground-truth set
- [ ] Ambiguous-verdict rule (OpenAlex says retracted, Crossref says not — which wins) — decide once, document it

---

## 7. Documentation reference index

When you need to look something up, go straight to the right doc.

| Question | Doc |
|----------|-----|
| What are the 7 verdict states and their colours? | `docs/06-VERIFICATION-PIPELINE.md` §1 |
| What's in the schema? Which indexes? | `docs/05-DATABASE-DESIGN.md` |
| What's the recursive CTE shape? | `docs/05` §6 |
| Which stored procs / triggers / views? | `docs/05` §7, §8, §9 |
| Roles and grants? | `docs/05` §11 |
| Retraction waterfall order? | `docs/06` §2 |
| Rate limits and credit budget? | `docs/03-DATA-SOURCES-LICENSING-BUDGET.md` |
| Upload validation chain? | `docs/12-SECURITY.md` §4 |
| API endpoint contracts? | `docs/07-API-CONTRACT.md` |
| UI state list and colours? | `docs/08-UI-UX-SPEC.md` |
| Ground-truth 8-node graph? | `docs/13-TESTING-QA.md` §3 |
| Common beginner traps? | `docs/15-BEGINNER-GAPS.md` |
| Phase-by-phase agent prompts? | `docs/16-AI-AGENT-MASTER-PROMPT.md` |
| Every locked decision? | `docs/DECISIONS.md` |

---

## 8. Daily working habits

- **Start of day:** open `PLAN.md`, look at today's row, review last commit (`git log -1 -p`). Note in a scratch file `docs/design/daily-log.md` what you plan to do today.
- **First hour:** the hardest thing on today's list. Never start with docs, chores, or setup — do them at the end when tired.
- **Every 90 min:** stand up, walk for 5 min. Solo builders burn out silently.
- **Every commit:** clear message. Small commits. Never commit a broken test suite (`pytest` should be green before every commit).
- **End of day:** update `docs/design/daily-log.md` — one line per accomplishment. `git push` if remote is set up.
- **End of week (Sunday):** roll `daily-log.md` up into the faculty update using the template in §10 below.

**Golden habits:**
1. Read `docs/` before coding a chunk, not while coding it
2. Write the test first when the behaviour is easy to state
3. `git commit` after every green test, not every hour
4. If you don't understand what a spec says, stop and re-read — do not guess

---

## 9. Emergency scope-cut plan

If you're behind at the end of any week, cut in this order (highest first).

**Cut without hesitation:**
1. Frontend polish (dark mode, animation, accessibility beyond basics)
2. PDF extraction (accept pasted references only)
3. Semantic Scholar client (Crossref + OpenAlex is enough)
4. `sp_recompute_report_risk` (keep the two required stored procs)
5. `v_report_summary` and `v_venue_risk` (`v_user_reports` alone satisfies "≥1 view")
6. EXPLAIN evidence file (mention in report as future work)

**Cut only if you must:**
7. Extra triggers beyond `trg_after_insert_retraction` and `trg_before_insert_report_item`
8. Waterfall live-API integration (use only local RW mirror — still demoable)
9. Any single verdict state beyond RETRACTED / CLEAN / UNVERIFIABLE

**NEVER cut:**
- The recursive CTE and its hand-computed test (this is the flagship)
- `sp_generate_report` with rollback
- `trg_after_insert_retraction`
- `trg_before_insert_report_item` (the no-false-clean guarantee)
- `v_user_reports`
- `ric_app` and `ric_reader` roles
- NL→SQL console with parameterised bound values
- Demo mode

If you're cutting from the "NEVER cut" list, contact your faculty guide first.

---

## 10. Weekly review template

Copy this into `docs/reviews/week-N.md` every Sunday. Print or email to faculty on Monday.

```markdown
# Weekly review — Week N — 2026-MM-DD

## What I planned
- ...

## What I built
- ... (commit hashes for evidence)

## What passed tests
- ... (test file names)

## What went wrong / what I learned
- ...

## What I could not finish, and why
- ...

## Next week's goal (one sentence)
- ...

## Questions for you (faculty guide)
- ...
```

Keep it under 1 page. Include a `git log --oneline --since="1 week ago"` printout.

---

## 11. Viva preparation checklist

Rehearse each of these out loud in W5 without notes. If you can't do one, you don't know that artefact well enough.

- [ ] Walk through the ER diagram, name every FK relationship
- [ ] Prove `paper` is in 3NF — state a candidate key, list an FD, demonstrate no transitive dependency
- [ ] Explain the recursive CTE line by line, using the 8-node fixture as the example
- [ ] Explain why `sp_generate_report` uses a single transaction (atomicity of a report — no partial reports)
- [ ] Explain what `trg_before_insert_report_item` prevents and why the check lives in the DB rather than the app
- [ ] Explain the SQL vs NoSQL split — one sentence per store
- [ ] Show `v_user_reports` blocking user B's rows in a live query
- [ ] Show `ric_reader` failing on an INSERT
- [ ] Type `'; DROP TABLE paper; --` into the NL→SQL console and explain why the schema is still intact
- [ ] Explain why UNVERIFIABLE outranks CLEAN in the severity order
- [ ] Explain the retraction waterfall — three sources, disagreement handling
- [ ] Explain what happens when the OpenAlex API is down (fall back to the local mirror)

**Likely faculty questions to prep answers for:**
- "Why MySQL and not just MongoDB?"
- "Prove your schema is in 3NF."
- "Why a recursive CTE and not an application-side traversal?"
- "What's the risk that your matching returns a wrong DOI, and how does your system communicate it?"
- "How do you prevent SQL injection in the NL→SQL console?"
- "What happens if two triggers fire on the same row — is there an order?"
- "Why is `UNVERIFIABLE` a separate state instead of showing CLEAN with low confidence?"
- "What does 'idempotent ingest' mean and why does it matter?"

---

## 12. Next step right now

You are here: **W1, Mon 2026-09-29**.

**First action** (30 min):
1. Open `docs/DECISIONS.md`
2. Fill the blank rows with the solo defaults from my message earlier (S3, G6, G7, top-of-file reviewer line)
3. `git add docs/DECISIONS.md && git commit -m "Fill DECISIONS.md with solo-scoped defaults"`

**Second action** (15 min):
Register OpenAlex API key + note a project email for Crossref polite pool. Write both to your `.env` (which is gitignored).

**Third action** (30 min):
Clone the Retraction Watch CSV mirror:

```bash
mkdir -p data
```

```bash
git clone https://gitlab.com/crossref/retraction-watch-data data/retraction-watch-data
```

Open the CSV, note the row count and distinct `RetractionNature` values.

**Fourth action** (2–3 hours):
Start the ER diagram on [dbdiagram.io](https://dbdiagram.io) using `docs/05-DATABASE-DESIGN.md` §2. Aim to finish the 5 core tables today: `paper`, `retraction`, `submission`, `reference`, `citation`.

When done — or when stuck — come back and say "done with Mon" or "stuck on X" and we go from there.

---

*This plan is a living document. When reality diverges from it, update the plan — do not silently drift.*
