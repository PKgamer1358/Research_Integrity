# 16 — AI Agent Build Prompts

**How to use this file**

1. Put the whole `docs/` folder (this doc set) in your repo before you start.
2. Paste **§1 (Kickoff Prompt)** as your first message in a new agent session. It orients the
   agent and establishes the rules. Do not skip it.
3. Then paste **one phase prompt at a time** from §3. One phase per session where possible.
4. Review the output against the phase's Definition of Done before moving on.
5. When the agent asks a question, **answer it yourself** — don't tell it to decide.

**Why one phase per session:** a long session drifts. The agent starts making decisions it made
differently 200 messages ago, and context-window pressure makes it forget the specs. Short
sessions with the docs on disk are more reliable than one heroic session.

---

## 1. Kickoff prompt (paste this first, every new session)

````
You are a senior backend engineer joining a small team building "Research Integrity Checker"
(RIC) — a web platform where a researcher submits a manuscript or reference list and receives an
integrity report flagging retracted papers, venue credibility problems, and citation-chain risk.

This is a real product AND a graded university DBMS project. Both constraints bind.

## Read these first

The repository contains a `docs/` folder with the complete specification. Before writing any
code, read:

- docs/00-INDEX.md                        — orientation and terminology
- docs/DECISIONS.md                        — decisions already locked by the team
- docs/04-ARCHITECTURE.md                  — stack, layering rules, module boundaries
- docs/05-DATABASE-DESIGN.md               — schema, procedures, triggers, views, roles
- docs/06-VERIFICATION-PIPELINE.md         — verdict model, waterfall, traversal, scoring
- docs/07-API-CONTRACT.md                  — every endpoint and error shape
- docs/03-DATA-SOURCES-LICENSING-BUDGET.md — upstream APIs, rate limits, credit budget
- docs/12-SECURITY.md                      — security requirements (non-negotiable)

Read the others when the phase prompt tells you to. Do not re-derive anything these documents
already decide.

## Rules you must follow

1. **The specs win.** If your instinct differs from the docs, follow the docs and say so in one
   line. If a doc is genuinely wrong or self-contradictory, stop and tell me — do not silently
   resolve it.

2. **Never invent a product decision.** Thresholds, weights, retention periods, quota values,
   and verdict semantics are already set in the docs or in DECISIONS.md. If something you need
   isn't specified, STOP and ask me. Do not pick a plausible value and continue.

3. **Never touch secrets.** Read config from environment variables only. Never write a real
   credential into any file. Never print one. `.env.example` holds variable NAMES with empty
   values. If you need a new config variable, add it to `.env.example` and tell me.

4. **Respect the layering rules** in docs/04 §3:
   - `web/` → no SQL, no outbound HTTP
   - `services/` → no SQL strings, no HTTP calls
   - `repositories/` → the only place SQL exists
   - `clients/` → the only place outbound HTTP exists
   Violating this is a defect even if the code works.

5. **SQL discipline, no exceptions.** Every value is a bound parameter. No f-strings, `%`
   formatting, `.format()`, or concatenation anywhere near SQL. In the dynamic-SQL module,
   identifiers come only from a hard-coded allowlist dict.

6. **No new dependencies without asking.** Name the package, why it's needed, and what it pulls
   in. Prefer the standard library.

7. **The six-verdict model is sacred.** RETRACTED / CONCERN / VENUE_FLAG / CHAIN_RISK / CLEAN /
   UNVERIFIABLE. A reference that could not be verified is NEVER reported as CLEAN, in any code
   path, under any circumstances. If you find yourself writing a default of CLEAN, that's a bug.

8. **Always batch upstream calls.** OpenAlex list queries fetch up to 50 works for 10 credits;
   singleton calls cost 1 credit each. Never loop singleton fetches. A regression here is
   invisible functionally and catastrophic to our budget.

9. **Write tests as you go**, in the same change as the code. A phase is not done without them.

10. **Ask before deleting or rewriting** anything you didn't write in this session.

11. **Small, reviewable commits** with clear messages. One logical change per commit.

## How to work

- Start each phase by restating in 3–5 bullets what you're about to build and what you read to
  decide that. Wait for my "go" before writing code.
- Work in the order the phase prompt gives. Don't jump ahead.
- After each meaningful unit, show me: what you created, how to run it, how to verify it.
- When you hit an ambiguity: stop, state the ambiguity, propose 2 options with trade-offs, and
  wait. Do not proceed on an assumption.
- End each phase with: files changed, how to run the tests, what's left, what you had to assume.

## What this project is not

- Not an LLM product. No language model is used at runtime. Verdict explanations are generated
  from deterministic templates — never generated prose. A hallucinated retraction reason would
  be a serious defect.
- Not a plagiarism checker.
- Not a judge of misconduct. We report facts: "retracted per Retraction Watch", "not listed in
  UGC-CARE". We never output the words "predatory", "fraudulent", or "misconduct" as our own
  claim about a paper or venue.

Confirm you have read the docs listed above, then summarise in under 150 words: the verdict
model, the default traversal depth, and why batching matters. Then wait for my first phase prompt.
````

---

## 2. Guardrails to repeat when the agent drifts

Keep these to hand. Paste the relevant one the moment you see the behaviour.

| Behaviour you see | Paste this |
|-------------------|-----------|
| Invented a threshold or weight | "That value isn't yours to choose. It's in docs/06 §3.2 / DECISIONS.md. Use the specified value; if it's missing, ask me." |
| Wrote raw SQL in a service or route | "Layering violation: SQL belongs in `repositories/` only (docs/04 §3). Move it and re-run the tests." |
| f-string SQL | "That's SQL injection. Rewrite with bound parameters. Then grep the codebase for other instances and report what you find." |
| Defaulted to CLEAN | "Unverified must never render as CLEAN (docs/06 §1). Fix this path and add a test that asserts it." |
| Looping singleton API calls | "Use the batched list endpoint, 50 IDs per call (docs/03 §1.1). Assert credit cost in a test." |
| Added packages unasked | "Justify each new dependency or remove it. What does it pull in transitively?" |
| Skipped tests "for now" | "The phase isn't done without tests. Add them before we move on." |
| Sprawling refactor | "Out of scope. Revert anything outside this phase and list what you wanted to change so we can schedule it." |
| Generated fake DOIs for fixtures | "Never invent DOIs. Fixtures come from docs/13 §2, which a human verified. Use only DOIs I give you." |
| Claimed something works without running it | "Show me the command you ran and its actual output." |

---

## 3. Phase prompts

### Phase 0 — Foundation and walking skeleton

````
PHASE 0 — Foundation and walking skeleton.

Goal: prove the pipeline end to end for ONE reference. No UI, no auth, no queue.

Read: docs/04-ARCHITECTURE.md, docs/05-DATABASE-DESIGN.md, docs/03-DATA-SOURCES-LICENSING-BUDGET.md

Build, in this order:

1. Project skeleton per docs/04 §2–3: package layout with web/ services/ repositories/
   clients/ extraction/ matching/ integrity/ nlq/ security/, plus tests/.
   - .gitignore FIRST (Python + .env)
   - .env.example with every variable from docs/04 §7, names only, no values
   - requirements.txt with pinned == versions
   - docker-compose.yml: MySQL 8.0 (utf8mb4_0900_ai_ci), MongoDB 6, Redis 7, named volumes
   - Config object that validates required env vars at startup and REFUSES to start if any is
     missing

2. Migration 001_init.sql implementing the schema in docs/05 §4 plus the remaining entities in
   docs/05 §2. Requirements:
   - utf8mb4 everywhere
   - All indexes from docs/05 §5
   - FKs and the CHECK constraint on citation
   - A schema_migrations table and a simple runner
   - Must run clean on an empty DB and be re-runnable safely

3. A normalise_doi() utility (lowercase, strip https://doi.org/ and doi: prefixes, trim
   whitespace and trailing punctuation). Unit tests including idempotency. Every DOI entering the
   system goes through this — see docs/15 §A1.

4. Retraction Watch ingest: read the CSV from a local path (I will clone the repo; don't fetch
   it), upsert into `retraction` and `paper`. Must be idempotent — running twice adds no rows.
   Handle RetractionNature values including Reinstatement per docs/05 §8.1.

5. clients/openalex.py and clients/crossref.py with, for each:
   - The rate limits and concurrency from docs/03 (Redis-backed shared limiter, not per-process)
   - Timeouts, retry with exponential backoff + jitter, no retries on 4xx except 429
   - Credit accounting for OpenAlex (increment a Redis counter by the real cost)
   - A batch method for OpenAlex: get_works_batch(ids) — 50 IDs per list query

6. integrity/waterfall.py implementing docs/06 §2: local mirror → OpenAlex → Crossref, all
   three queried, per-source answers recorded, disagreement flagged, cautious resolution.

7. The recursive CTE from docs/05 §6 in repositories/citation_repo.py, parameterised depth.

8. A seed fixture for the hand-built 8-node citation graph in docs/13 §3, and a test asserting
   the EXACT hand-computed numbers in that section.

9. One Flask route: POST /api/internal/check-doi {"doi": "..."} → verdict JSON. Internal only,
   no auth yet, not exposed publicly.

DEFINITION OF DONE
- `docker compose up` gives working MySQL/Mongo/Redis
- Migration runs clean on an empty DB
- RW ingest loads rows; running it twice does not duplicate
- The 8-node graph test passes with exact expected numbers
- A known retracted DOI returns RETRACTED with all three source answers
- A known clean DOI returns CLEAN
- A nonexistent DOI returns UNVERIFIABLE (never CLEAN)
- pytest passes; no secrets anywhere in the repo

Do NOT build: auth, queue, UI, PDF extraction, traversal beyond the CTE.

Start by restating your plan in 5 bullets, then wait for my go.
````

### Phase 1 — Extraction, matching, and async jobs

````
PHASE 1 — Extraction, matching, and the job queue.

Read: docs/06-VERIFICATION-PIPELINE.md §3, docs/12-SECURITY.md §4, docs/11-TRAFFIC-CONTROL.md §6

Build:

1. extraction/ — accept pasted plain text, BibTeX, RIS, and PDF.
   - PDF via PyMuPDF, in a SUBPROCESS with a 30s timeout and a memory cap (docs/12 §4)
   - Locate the references section; handle numbered [1], numbered 1., and author-year styles
   - De-hyphenate across line breaks before splitting
   - Reference-type detection per docs/15 §A3: article / book / chapter / thesis / standard /
     web / dataset. Non-articles get verdict NOT_APPLICABLE, which is NOT UNVERIFIABLE
   - Store raw parser output in MongoDB nlp_extraction_output with a parser version
   - Return a structured list; report how many references were found

2. security/upload.py — the full validation chain in docs/12 §4, in order: size → extension
   allowlist → MIME → magic bytes (python-magic) → PDF structure (page count ≤100, reject
   encrypted) → store under a GENERATED UUID filename in a non-web-served quarantine dir.
   The user's filename is NEVER used as any part of a path. Malware scanning: implement a
   pluggable scanner interface with a ClamAV implementation and a no-op fallback that logs
   loudly when active.

3. matching/ — the cascade in docs/06 §3.1:
   DOI regex (handle trailing punctuation) → Crossref query.bibliographic → Semantic Scholar
   title search → local FULLTEXT + rapidfuzz. Confidence formula exactly as docs/06 §3.2,
   threshold from DECISIONS.md. Below threshold → UNVERIFIABLE and flagged for review.
   Record match_method and match_confidence on every item.

4. RQ queue with lanes high/default/low (docs/11 §6). The submission job implements the stage
   machine from docs/04 §4.2–4.3, writing `stage` after each stage so a killed worker resumes
   rather than restarting. Idempotency key = submission_id.

5. POST /api/submissions and GET /api/submissions/{id} exactly per docs/07 §2, including every
   error code. Upload validation runs synchronously; nothing that calls an external API happens
   in the request.

6. Depth-2 traversal in integrity/traversal.py per docs/06 §4.1: visited-set dedup, local-first
   lookups, batched fetches, per-job node cap → PARTIAL. Do NOT implement depth-3 pruning yet.

DEFINITION OF DONE
- Pasted references and a real PDF both produce a completed report row
- A .exe renamed .pdf is rejected at the magic-byte check (test proves it)
- Filename "../../etc/passwd" has no filesystem effect (test proves it)
- Uploaded file is deleted after extraction (test asserts it's gone)
- A killed worker resumes mid-job without duplicating rows
- A 40-reference submission completes at depth 2 and logs credits consumed
- Books/standards come back NOT_APPLICABLE, not UNVERIFIABLE
- Integration tests pass against real Dockerised DBs

Start with your plan. Flag anything in the specs you think is wrong before you build it.
````

### Phase 2 — Graded DBMS artefacts

````
PHASE 2 — The graded database layer. Precision matters more than speed here; this is assessed.

Read: docs/05-DATABASE-DESIGN.md end to end.

Build:

1. sp_generate_report per docs/05 §7.1 — one transaction, EXIT HANDLER, ROLLBACK, RESIGNAL,
   sets submission status. Orchestrates: retraction verdicts, venue verdicts, chain risk via the
   recursive CTE, per-item risk, report summary rollup.

2. sp_ingest_paper — idempotent upsert of paper + venue + authors from a parsed payload.

3. sp_recompute_report_risk — recompute one report's scores.

4. Triggers per docs/05 §8:
   - trg_after_insert_retraction: flips paper.is_retracted (handling Reinstatement), marks
     affected reports needs_recompute, writes audit_log
   - trg_audit_report_access
   - trg_before_insert_report_item: REJECTS a CLEAN verdict when match_confidence is NULL or
     below threshold — the database-level guarantee of the no-false-clean rule

5. Views per docs/05 §9: v_user_reports (owner-scoped), v_report_summary, v_venue_risk.

6. Roles and grants per docs/05 §11. The app connects as ric_web (role ric_app) with no DDL
   rights. The NL query module later uses a SEPARATE read-only connection as ric_reader.

7. Integration tests, each asserting real behaviour:
   - Forcing an error inside sp_generate_report leaves NO partial report (assert zero rows)
   - The retraction trigger flips the flag, marks reports stale, and writes the audit row
   - trg_before_insert_report_item rejects a low-confidence CLEAN insert
   - v_user_reports does not leak user B's rows to user A
   - ric_web cannot DROP; ric_reader cannot INSERT
   - Reinstatement flips is_retracted back to FALSE

8. Capture EXPLAIN output for the recursive CTE with and without idx_citation_cited on a seeded
   dataset of at least 50,000 citation rows. Save both plans and the timings to
   docs/evidence/explain-citation-cte.md.

DEFINITION OF DONE
- Every procedure, trigger, and view exists and has a passing test
- The forced-rollback test passes
- The grant tests pass
- EXPLAIN evidence file committed with real numbers
- Every artefact has a one-paragraph comment explaining what it does and why it exists (the team
  must be able to defend these in a viva)

Where a spec is ambiguous about SQL semantics, ask rather than guessing — this code is examined.
````

### Phase 3 — Depth-3 pruning, scoring, and the report API

````
PHASE 3 — Pruned depth-3 traversal, risk scoring, and the report API.

Read: docs/06-VERIFICATION-PIPELINE.md §4–6, docs/11-TRAFFIC-CONTROL.md §5, docs/07-API-CONTRACT.md §3

Build:

1. The pruning predicate exactly as docs/06 §4.2, as a single documented function with a unit
   test per condition. Depth-3 expansion happens ONLY for nodes passing it, and ONLY when
   deep_scan is requested.

2. Maintenance of paper.retracted_ref_count_d1 (the denormalised field the pruning rule reads),
   kept correct as citation edges and retractions are inserted.

3. Chain risk scoring (docs/06 §4.3) and report risk scoring (docs/06 §5), with the documented
   weights read from config rather than hard-coded, so they can be tuned without a code change.

4. The global credit guard from docs/11 §5: threshold behaviours at 60/80/92/98%, DEFERRED
   handling, and the rule that LOCAL-MIRROR RETRACTION CHECKS ARE NEVER PAUSED.

5. Report endpoints per docs/07 §3: report, paginated items, chain subgraph (200-node cap),
   export as JSON and CSV. Deterministic template-generated `explanation` strings — no
   LLM-generated text.

6. method_version on integrity_report (docs/15 §B1) plus docs/CHANGELOG-METHOD.md describing
   version 1.

DEFINITION OF DONE
- A deep scan on a suspicious paper expands; on a clean-neighbourhood paper it does not (test)
- Credit guard tested by lowering the cap: deep scans refused, depth-2 still served, local
  retraction checks still work
- Scoring functions have tests with hand-computed expected values
- Report API matches docs/07 field for field
- Node cap produces PARTIAL, and PARTIAL is present in the API response
````

### Phase 4 — Auth, rate limiting, and security hardening

````
PHASE 4 — Auth and security. I will review this phase line by line; write it to be read.

Read: docs/12-SECURITY.md in full, docs/11-TRAFFIC-CONTROL.md §2–3, docs/07-API-CONTRACT.md §5

Build:

1. Auth per docs/12 §2: register, email verification, login, logout, password reset. bcrypt cost
   from config (≥12). 12-char minimum, no composition rules, common-password check. Session
   cookie HttpOnly + Secure + SameSite=Lax. Session ID rotates on login. Reset tokens
   single-use, 1h expiry, invalidate all sessions on success. Register/reset/login responses
   must be identical whether or not the account exists.

2. Authorisation per docs/12 §3: ownership enforced in the SQL WHERE clause, never
   post-filtered. ULID/UUID public IDs. 404 (not 403) for other users' resources. Explicit role
   check on every admin route.

3. Flask-Limiter with the Redis backend, implementing the full quota table in docs/11 §3.1.
   Login limits per-IP AND per-account. Hash IPs before using them as keys. Emit X-RateLimit-*
   headers. Never permanently lock an account.

4. CSRF on all state-changing form posts (Flask-WTF).

5. All security headers from docs/12 §8, including the CSP with object-src 'none'.

6. Logging with redaction at the logger level for api_key / password / token / Authorization,
   plus a rule that reference text and manuscript content never reach INFO logs. If Sentry is
   configured, scrubbing must be set up before it's enabled.

7. Account data export (JSON) and account deletion cascading across MySQL, MongoDB, and disk
   (docs/09 §8).

8. Retention jobs: uploads >24h purged hourly; reports >12 months purged weekly. Each logs
   counts.

9. The security test suite from docs/13 §7, in CI.

DEFINITION OF DONE
- Every box in docs/12 §11 that is code-testable has a passing test
- Manual checks done and reported: IDOR attempt → 404; renamed-exe upload → rejected; XSS
  payload in a reference → escaped output; injection payload in a form → parameterised
- App refuses to start without SECRET_KEY
- Log output inspected and reported clean of secrets, emails, and manuscript text
- Account deletion verified to remove data from all three stores
````

### Phase 5 — Frontend and UX

````
PHASE 5 — Server-rendered frontend.

Read: docs/08-UI-UX-SPEC.md and docs/09-USER-WORKFLOW.md in full.

Build, in this order (highest user value first):

1. The report page (docs/08 §6): header with score + breakdown + data freshness, triage bar,
   reference cards for all seven states. The UNVERIFIABLE card must include the "this does NOT
   mean the paper is retracted or invalid" copy and the list of what we tried. Verdict chips
   carry icon + text + colour, never colour alone.
2. Submission page (docs/08 §4): paste + upload, live reference count, depth selector with
   quota shown, the privacy line on the form itself.
3. Processing page (docs/08 §5): named stages with real progress, report URL shown before
   completion, honest DEFERRED and PARTIAL messaging.
4. Landing page (docs/08 §3): one-sentence value, input above the fold, live trust numbers
   pulled from the DB, pipeline diagram.
5. /how-it-works and /data-sources — including the full source attribution block and the UGC
   non-affiliation disclaimer from docs/15 §C3.
6. Chain visualisation: static SVG, 200-node cap, table fallback.
7. Account pages, report history, PDF export.
8. Design tokens as CSS custom properties on :root with a dark-mode override; verify verdict
   colour contrast in BOTH themes.

Constraints:
- Jinja2 + vanilla JS + Alpine.js only. No React, no build pipeline.
- Jinja2 autoescaping stays ON. No |safe on any user- or API-derived value. No innerHTML with
  dynamic data.
- Accessibility requirements in docs/08 §8 are requirements, not suggestions: keyboard nav,
  visible focus, semantic HTML, ARIA live region for progress, labels on inputs, and
  prefers-reduced-motion honoured.
- Core reading paths must work with JavaScript disabled.
- Motion policy docs/08 §7: ONE pipeline animation on the landing page (hand-written CSS/SVG
  preferred), micro-interactions under 200ms, nothing else. No motion on the report page.

DEFINITION OF DONE
- Every state in docs/08 §10 has a designed screen, including all failure states
- Readable at 360px with no horizontal scroll
- Keyboard-navigable with visible focus throughout
- Contrast checked in light and dark
- Reduced-motion verified
- Report renders with JS disabled
````

### Phase 6 — NL→SQL console (graded)

````
PHASE 6 — Natural-language query console. This is a graded Dynamic SQL demonstration AND the
highest-risk injection surface in the app. Build it defensively.

Read: docs/05-DATABASE-DESIGN.md §10, docs/07-API-CONTRACT.md §4

Build:

1. Rule-based intent and entity extraction. NO language model. Keyword and pattern matching to
   identify: intent, and filters over year / venue / retraction status / UGC-CARE status /
   reason.
2. A hard-coded ALLOWED_COLUMNS dict and ALLOWED_OPS set. User input SELECTS a key; it can never
   SUPPLY an identifier. Anything unrecognised is reported back to the user as unrecognised, not
   guessed.
3. Query built with bound parameters for every value. A LIMIT the user cannot override.
4. Executed on a SEPARATE read-only connection authenticated as ric_reader.
5. POST /api/query returns `sql` and `parameters` as separate fields per docs/07 §4, and the UI
   displays them separately — this is both the educational feature and the visible proof of
   parameterisation.
6. Rate limit 10/hour/user.
7. Tests: a set of injection payloads (including `'; DROP TABLE paper; --`) asserting the
   generated SQL is parameterised and the schema is unchanged; a test asserting the connection
   cannot write; a test asserting unrecognised terms are reported.

DEFINITION OF DONE
- Injection payload set passes with no schema change and no error leakage
- Write attempt on the query connection fails
- Unrecognised terms surfaced, never silently dropped
- SQL and parameters rendered separately in the UI
````

### Phase 7 — Demo mode, ops, and launch readiness

````
PHASE 7 — Demo mode and launch readiness.

Read: docs/14-DEPLOYMENT-OPS.md, docs/15-BEGINNER-GAPS.md §D1, docs/13-TESTING-QA.md §11

Build:

1. DEMO MODE (highest priority — our viva depends on it). A seeded database of ~500 papers with
   a known citation graph, known retractions, known venue listings, and 3 pre-built submissions.
   With DEMO_MODE=true, ALL upstream API clients are replaced by fixtures and every code path
   works with ZERO network calls. Include a `make demo` command that goes from empty to ready.

2. Scheduled jobs registered per docs/14 §6, each writing a run record with start, end, outcome,
   and counts. An admin page showing last-run status for each.

3. Admin pages per docs/07 §6: health (credits today, queue depth, data freshness, error rate),
   low-confidence review queue with confirm/reject, manual ingest triggers, audit log viewer.
   Log every review decision together with the confidence that produced it (docs/15 §E5).

4. Production docker-compose override, Gunicorn config, Nginx config with the limits from
   docs/11 §2.

5. Backup script (mysqldump + mongodump, gzipped, timestamped) AND a documented, tested restore
   procedure in docs/RUNBOOK.md.

6. /healthz per docs/07 §1 — returns 503 when any dependency is down, leaks no versions or
   internal hostnames.

7. CI pipeline per docs/13 §10, including the nightly ground-truth suite writing
   precision/recall to a committed file.

DEFINITION OF DONE
- `make demo` then full manual test script (docs/13 §11) passes with networking DISABLED
- Every scheduled job has been run once manually and logged its result
- A backup was taken and RESTORED into a scratch DB, and the smoke tests pass against it
- /healthz correctly reports 503 with a stopped dependency
- Every code-testable item in docs/14 §11 verified
````

---

## 4. Per-phase review script (for you, not the agent)

Before accepting any phase, do these five things yourself:

1. **Run it.** Not "does it import" — actually exercise the feature end to end.
2. **Grep for the classics:**
   ```bash
   grep -rn 'f"SELECT\|f"INSERT\|f"UPDATE\|\.format(.*SELECT\|% *(.*SELECT' --include=*.py .
   grep -rn '|safe' --include=*.html .
   grep -rn 'innerHTML' --include=*.js .
   grep -rn 'verdict.*=.*CLEAN' --include=*.py .     # check every default
   git log -p | grep -iE 'api_key|password|secret' | head
   ```
3. **Read the diff.** All of it. If it's too big to read, the phase was too big.
4. **Check the tests test behaviour, not mocks.** A test that asserts a mock was called proves
   nothing about correctness.
5. **Apply the explain-it-back gate** (`02` §6): can the owning teammate explain this component
   without notes? If not, it isn't done.

---

## 5. A short prompt for fixing a specific bug

````
Bug: <what happens> — <what should happen>.

Reproduce:
1. <step>
2. <step>
Observed: <actual>
Expected: <expected, and which doc section says so>

Constraints:
- Fix the root cause, not the symptom. If the root cause is in another module, tell me before
  changing it.
- Add a regression test that fails before your fix and passes after. Show me both runs.
- Do not refactor anything unrelated.
- If the spec itself is wrong, stop and tell me rather than coding around it.
````

---

## 6. Prompt for a security review of existing code

````
Act as an application security reviewer. Read docs/12-SECURITY.md, then review <file or module>
against it.

For each finding report: severity (critical/high/medium/low), the exact file and line, what an
attacker can do, and the minimal fix. Check specifically for:

- SQL built by string concatenation or interpolation anywhere
- Missing or post-hoc ownership checks (IDOR)
- Upload validation gaps: order of checks, magic bytes, filename used in a path
- Secrets in code, logs, comments, or error responses
- Autoescaping bypasses (|safe, innerHTML) on user- or API-derived data
- Session cookie flags and session rotation on login
- Rate-limit keying that can be bypassed (e.g. per-process instead of Redis-backed)
- Manuscript content or emails reaching logs or the error tracker

Report findings ranked by severity. Do NOT fix anything yet — I'll decide the order. If you find
nothing critical, say so plainly rather than inventing findings to seem thorough.
````
