# 04 — System Architecture

**Purpose:** components, boundaries, and the exact path a submission takes through the system.
This is the file the agent reads to know *what modules to create and what each is allowed to do*.

---

## 1. Stack (locked — do not substitute)

| Layer | Technology | Why this and not alternatives |
|-------|-----------|-------------------------------|
| Language | Python 3.11+ | Course constraint (no PHP); best ecosystem for the API/NLP work |
| Web framework | Flask 3.x | Named in the synopsis; small enough to understand fully |
| WSGI server | Gunicorn | Flask's dev server is not a production server |
| Reverse proxy | Nginx (or the host's built-in) | TLS termination, static files, request size limits |
| Relational DB | MySQL 8.0 | Required: recursive CTEs, stored procedures, triggers, views, GRANT/REVOKE |
| Document store | MongoDB 6+ | Required by synopsis for raw API/NLP payloads |
| Cache + queue broker | Redis 7 | Cache, rate-limit counters, and RQ job broker in one |
| Job queue | **RQ** (not Celery) | Same outcome, a fifth of the concepts. You must understand what you ship |
| Templating | Jinja2 (server-rendered) | No SPA. Faster to build, better SEO for a landing page, fewer moving parts |
| Frontend JS | Vanilla + Alpine.js for interactivity | No React build pipeline needed for this UI |
| PDF text | PyMuPDF (`fitz`) | v1 extraction |
| Reference parsing | Regex + `rapidfuzz` | `rapidfuzz` over `fuzzywuzzy` — faster, actively maintained, same API shape |
| Auth | Flask-Login + bcrypt (cost ≥12) | Synopsis specifies bcrypt; argon2id is better if you're free to choose |
| Forms/CSRF | Flask-WTF | CSRF protection you don't have to hand-roll |
| Rate limiting | Flask-Limiter (Redis backend) | See `11` |
| Migrations | Alembic, or numbered SQL files | Either is fine — but **pick one and never edit an applied migration** |
| Tests | pytest | |
| Local infra | Docker Compose | MySQL + MongoDB + Redis identical for all three teammates |

**Deferred to v2:** GROBID (needs 3–4 GB RAM), Elasticsearch, any SPA framework, Celery.

---

## 2. Component map

```
┌──────────────────────────────────────────────────────────────────────┐
│ Browser                                                              │
│  landing · upload · report view · NL query console · account         │
└───────────────────────────────┬──────────────────────────────────────┘
                                │ HTTPS
┌───────────────────────────────▼──────────────────────────────────────┐
│ Nginx — TLS, 10 MB body cap, static assets, basic connection limits  │
└───────────────────────────────┬──────────────────────────────────────┘
┌───────────────────────────────▼──────────────────────────────────────┐
│ Flask app (Gunicorn, 2–4 workers)                                    │
│                                                                      │
│  web/          blueprints: public, auth, submissions, reports, query │
│  services/     business logic — NO SQL strings, NO HTTP calls        │
│  repositories/ ALL database access lives here                        │
│  clients/      ALL outbound HTTP lives here (openalex, crossref, …)  │
│  extraction/   PDF → text → references                              │
│  matching/     reference → DOI → paper_id                           │
│  integrity/    waterfall checks + risk scoring                       │
│  nlq/          natural-language → parameterised dynamic SQL          │
│  security/     authn, authz, upload validation, audit                │
└──────┬────────────────┬──────────────────┬───────────────┬───────────┘
       │                │                  │               │
┌──────▼──────┐  ┌──────▼──────┐   ┌───────▼──────┐  ┌─────▼────────┐
│  MySQL 8    │  │ MongoDB     │   │  Redis       │  │ RQ workers   │
│  verified   │  │ raw payloads│   │ cache, rate  │  │ (1–2 procs)  │
│  structured │  │ NLP output  │   │ limits, queue│  │              │
│  data       │  │ audit blobs │   │              │  │              │
└─────────────┘  └─────────────┘   └──────────────┘  └──────┬───────┘
                                                             │
                                  ┌──────────────────────────▼───────┐
                                  │ Upstream APIs                    │
                                  │ OpenAlex · Crossref · DOAJ · S2  │
                                  │ (rate-limited, budget-guarded)   │
                                  └──────────────────────────────────┘

Scheduled jobs (cron / RQ-scheduler):
  · daily   — pull Retraction Watch CSV → MySQL, refresh is_retracted TTL cache
  · monthly — refresh DOAJ mirror
  · manual  — refresh UGC-CARE list (no feed exists)
  · daily   — purge expired uploads and reports past retention
```

---

## 3. Layering rules (enforce these; they are what keep the codebase reviewable)

1. **`web/` never touches a database or an external API.** Blueprints validate input, call a
   service, render a template or return JSON.
2. **`services/` contains no SQL strings and no `requests` calls.** It orchestrates
   repositories and clients.
3. **`repositories/` is the only place SQL exists.** Every query is parameterised. Stored
   procedure calls live here too.
4. **`clients/` is the only place outbound HTTP exists.** Each client owns its own rate
   limiter, retry policy, timeout, and credit accounting.
5. **No business logic in templates.** If a template needs a computed value, compute it in the
   service and pass it in.
6. **Every function that can fail returns a typed result or raises a domain exception** — never
   returns `None` to mean "something went wrong".

Why this matters beyond tidiness: when the examiner asks "show me where SQL injection is
prevented", you point at one directory. When an agent writes code, these boundaries are what
stop it from scattering raw SQL and API calls across 40 files.

---

## 4. The submission lifecycle (the core flow)

### 4.1 Synchronous part (< 2 seconds, in the request)

```
POST /api/submissions
  1. Rate-limit check (per IP for anon, per user for logged-in)
  2. CSRF validation
  3. Size check BEFORE reading body into memory
  4. File type validation: extension + MIME + magic bytes
  5. Malware scan (see 12-SECURITY §4)
  6. Persist file to a non-web-served quarantine path with a generated UUID name
  7. INSERT submission row  → status = QUEUED
  8. Enqueue RQ job
  9. Return 202 Accepted + { submission_id, poll_url }
```

**Nothing that calls an external API happens here.** If your upload endpoint waits on
Crossref, one slow upstream takes down uploads for everybody.

### 4.2 Asynchronous part (the RQ worker)

```
Stage 1 — EXTRACTING
  · PDF → text (PyMuPDF) or accept pasted text/BibTeX/RIS directly
  · Locate the references section
  · Split into individual reference strings
  · Store raw parse output → MongoDB nlp_extraction_output
  · Delete the original uploaded file  ← do this as early as possible
  · If 0 references found → status = FAILED_EXTRACTION, user gets a useful message + paste fallback

Stage 2 — MATCHING (per reference)
  · Regex DOI from the string           → if found, normalise it
  · No DOI? → Crossref query.bibliographic (list query: respect 3 req/s, 3 concurrent)
  · Still nothing? → Semantic Scholar title search (background, 1 req/s)
  · Fuzzy-verify the candidate: title similarity + author-set overlap + year proximity
  · Record match_confidence (0.0–1.0) and match_method
  · Below threshold → verdict UNVERIFIABLE, flag for review queue
  · Upsert paper row; store raw API response → MongoDB raw_api_responses

Stage 3 — CHECKING (per matched reference)
  · Retraction waterfall (see 06 §2): local RW mirror → OpenAlex is_retracted → Crossref update-to
  · Venue check: venue_listing join → UGC-CARE / DOAJ status
  · Record each source's answer separately, and whether they disagreed

Stage 4 — TRAVERSING (the citation chain)
  · Depth 1: already have it (the user's references)
  · Depth 2: batch-fetch referenced_works for all depth-1 nodes (50 IDs/call)
  · Depth 3: ONLY for nodes passing the pruning rule (03 §4.3), and only if deep_scan = true
  · Persist every node → paper, every edge → citation
  · Respect: per-job node cap, global credit guard, visited-set dedup

Stage 5 — SCORING
  · CALL sp_generate_report(submission_id)
  · Inside ONE transaction: recursive CTE computes depth-weighted chain risk,
    ReportItem rows inserted, report summary computed, COMMIT (ROLLBACK on any failure)

Stage 6 — DONE
  · status = COMPLETE
  · Optional email notification
  · Report becomes viewable
```

### 4.3 Job state machine

```
QUEUED ──► EXTRACTING ──► MATCHING ──► CHECKING ──► TRAVERSING ──► SCORING ──► COMPLETE
   │            │             │            │             │            │
   │            ▼             ▼            ▼             ▼            ▼
   │      FAILED_        (per-ref        (per-ref     DEFERRED ──┐  FAILED_
   │      EXTRACTION      failures are    failures     (credits   │  SCORING
   │                      recorded, not   recorded)    exhausted) │
   │                      fatal)                            │     │
   └──────────────────────────────────────────────────────◄─┴─────┘
                                                      (retry next window)
PARTIAL — terminal state when the node cap or credit guard was hit but a
          usable report exists. MUST be labelled as partial in the UI.
```

**Rules:**
- A single reference failing never fails the whole job. Record the failure as that
  reference's verdict and continue.
- `DEFERRED` is not an error. It means "we ran out of budget, we'll resume". Tell the user that
  honestly with a real ETA.
- `PARTIAL` must be visually distinct in the UI. A partial report presented as complete is a
  lie by omission.
- Store `status`, `stage`, `progress_pct`, and `status_detail` on the submission row so the
  poll endpoint can show real progress instead of a spinner.

---

## 5. Idempotency and restartability

Workers get killed — free tiers restart containers, deploys happen mid-job. Design for it:

- Every stage writes its output before the next begins. A restarted job resumes from its
  recorded `stage` rather than from scratch.
- All paper/citation writes are **upserts** keyed on DOI (or OpenAlex ID when no DOI).
- The RW CSV ingest must be safely re-runnable — running it twice must not duplicate rows or
  double-fire the retraction trigger.
- Give every job an idempotency key = `submission_id`. Enqueueing the same submission twice
  must not produce two reports.

---

## 6. What lives in MySQL vs MongoDB (the graded justification)

**MySQL — verified, structured, relationally queried, integrity-constrained:**
papers, authors, institutions, venues, venue listings, citation edges, retraction records,
users, reports, report items, audit log.
*Why:* these have fixed schemas, foreign-key relationships, and are queried relationally —
especially the recursive citation traversal, which requires a recursive CTE over a
self-referencing table. Referential integrity matters: a report item must point at a real paper.

**MongoDB — raw, variable-schema, write-once, never joined:**
`raw_api_responses` (complete JSON from OpenAlex/Crossref/S2 as received),
`nlp_extraction_output` (parser output, candidate matches, confidence scores, parser version),
`user_uploads_meta` (extraction metadata for files, not the files themselves).
*Why:* upstream API payloads change shape without notice and are deeply nested; forcing them
into relational columns would mean a migration every time OpenAlex adds a field. These are
kept for audit, debugging, and reprocessing — never queried in the user-facing path.

**The rule that makes this defensible:** *if the user-facing report depends on it, it's in
MySQL. If it exists so we can reprocess or audit later, it's in MongoDB.* State it that way in
your report; it's a clean, principled split rather than "we used both because the rubric said so".

---

## 7. Configuration

All config via environment variables, loaded once at startup into a typed config object.

```
# Database
MYSQL_HOST / MYSQL_PORT / MYSQL_DB / MYSQL_USER / MYSQL_PASSWORD
MONGO_URI / MONGO_DB
REDIS_URL

# Upstream
OPENALEX_API_KEY            # REQUIRED since 2026-02-13
CROSSREF_MAILTO             # your project email — polite pool
SEMANTIC_SCHOLAR_API_KEY

# Budget guards
OPENALEX_DAILY_CREDIT_CAP=100000
OPENALEX_CREDIT_ALERT_PCT=80
MAX_NODES_PER_JOB=5000
DEFAULT_TRAVERSAL_DEPTH=2
DEEP_SCAN_MAX_DEPTH=3

# Limits
MAX_UPLOAD_BYTES=10485760
MAX_REFERENCES_PER_SUBMISSION=300
ANON_SUBMISSIONS_PER_DAY=3
USER_SUBMISSIONS_PER_DAY=25
USER_DEEP_SCANS_PER_DAY=2

# Security
SECRET_KEY
SESSION_COOKIE_SECURE=true
BCRYPT_ROUNDS=12
UPLOAD_QUARANTINE_DIR=/var/ric/quarantine

# Retention
UPLOAD_RETENTION_HOURS=24
REPORT_RETENTION_DAYS=365
```

The app must **refuse to start** if a required secret is missing. Silent fallback to a default
secret key is how projects get compromised.

---

## 8. Observability minimum

| Signal | Implementation |
|--------|---------------|
| Structured logs | JSON lines, one per request + one per job stage transition. Include `submission_id`, never include file contents or reference text |
| Errors | Sentry free tier |
| Credit consumption | Counter in Redis, incremented by every OpenAlex call; exposed on an admin page |
| Queue depth | RQ dashboard or a simple admin endpoint |
| Data freshness | Timestamp of last successful RW pull, surfaced on the admin page *and* in the report footer |
| Health endpoint | `/healthz` — checks MySQL, MongoDB, Redis connectivity. Returns 503 if any is down |

Log **stage transitions**, not per-reference detail. Per-reference logging on a 300-reference
submission with depth-3 expansion will bury you and may leak manuscript content into logs.
