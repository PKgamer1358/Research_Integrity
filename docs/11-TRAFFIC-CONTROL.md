# 11 — Traffic Control, Rate Limiting, and Capacity

**Purpose:** how the system stays up and stays within budget when traffic is unpredictable.

**The core insight for this product:** your binding constraint is not your own CPU. It's
**other people's rate limits** — 100,000 OpenAlex credits/day, 3 concurrent Crossref requests,
1 Semantic Scholar request/second. Traffic control here means controlling your *outbound* calls
at least as carefully as your inbound ones.

---

## 1. The four layers of control

```
                      INBOUND                          OUTBOUND
  ┌──────────────────────────────────┐   ┌────────────────────────────────┐
  │ L1  Edge / Nginx                 │   │ L3  Per-upstream throttles     │
  │  · connection limits             │   │  · client-side rate limiters   │
  │  · 10 MB body cap                │   │  · concurrency semaphores      │
  │  · slow-request timeouts         │   │  · retry with backoff+jitter   │
  ├──────────────────────────────────┤   ├────────────────────────────────┤
  │ L2  Application (Flask-Limiter)  │   │ L4  Global budget guard        │
  │  · per-IP limits                 │   │  · daily credit counter        │
  │  · per-user quotas               │   │  · intake pause at threshold   │
  │  · per-endpoint limits           │   │  · per-job node cap            │
  └──────────────────────────────────┘   └────────────────────────────────┘
                      │                                  ▲
                      ▼                                  │
          ┌───────────────────────────────────────────────┴───┐
          │  Queue (RQ) — the buffer that decouples the two   │
          │  · bounded workers · priority lanes · dedup       │
          └──────────────────────────────────────────────────┘
```

The queue is what makes the whole thing work: inbound traffic spikes become queue depth rather
than upstream-limit violations or timeouts.

---

## 2. L1 — Edge controls (Nginx)

```nginx
client_max_body_size 10m;          # reject oversized uploads before Flask sees them
client_body_timeout 30s;
client_header_timeout 15s;
send_timeout 30s;

limit_conn_zone   $binary_remote_addr zone=perip:10m;
limit_req_zone    $binary_remote_addr zone=reqs:10m rate=30r/m;

location /api/ {
    limit_conn perip 10;
    limit_req  zone=reqs burst=20 nodelay;
    proxy_read_timeout 60s;
}

location /api/submissions {
    limit_req zone=reqs burst=5 nodelay;   # tighter — this one costs real money
}
```

**Why the body cap belongs here, not in Flask:** Flask reading a 500 MB upload into memory
before rejecting it is a trivial memory-exhaustion DoS. Nginx rejects it at the first bytes.
Set it in both places; Nginx is the one that saves you.

---

## 3. L2 — Application limits

### 3.1 Quota table

| Actor | Endpoint | Limit | Window | Enforced on |
|-------|----------|-------|--------|-------------|
| Anonymous | `POST /api/submissions` | 3 | 24 h | IP + session cookie |
| Anonymous | references per submission | 50 | per request | — |
| Anonymous | deep scan | **not allowed** | — | — |
| Registered | `POST /api/submissions` | 25 | 24 h | user_id |
| Registered | references per submission | 300 | per request | — |
| Registered | deep scan | 2 | 24 h | user_id |
| Registered | `POST /api/query` (NL→SQL) | 10 | 1 h | user_id |
| Registered | `GET /export?format=pdf` | 20 | 1 h | user_id |
| Any | `POST /api/auth/login` | 5 per IP, **10 per account** | 15 min | IP **and** account |
| Any | `POST /api/auth/password-reset-request` | 3 | 1 h | IP + email |
| Any | `POST /api/auth/register` | 5 | 1 h | IP |
| Any | `GET /api/submissions/{id}` (polling) | 60 | 5 min | IP |

**Two details that matter:**

- **Login limits must be per-account as well as per-IP.** Per-IP alone lets a distributed
  attacker try one password each from a thousand addresses against one account. Per-account
  alone lets one IP spray many accounts. You need both.
- **Never lock an account permanently** on failed logins — that hands an attacker a
  denial-of-service against your users. Use exponential delay plus a CAPTCHA step after N
  failures instead.

### 3.2 Implementation

Flask-Limiter with the Redis backend so limits are shared across Gunicorn workers. In-memory
limits are per-process and therefore effectively 4× looser than you think.

```python
limiter = Limiter(
    key_func=composite_key,          # user_id if authenticated, else hashed IP + session
    storage_uri=REDIS_URL,
    default_limits=["200 per hour"],
    headers_enabled=True,            # emit X-RateLimit-* automatically
)
```

**Hash IPs** before using them as Redis keys (`sha256(ip + SECRET_SALT)`). Raw IPs in a cache
you may later dump for debugging are personal data under DPDP; the hash works identically as a
key.

### 3.3 The quota UX rule

Always show remaining quota **before** the user commits to an action (`08` §4), and on a 429
return the exact reset time, not "try again later". Users tolerate limits they can see and plan
around; they resent limits that ambush them.

---

## 4. L3 — Outbound throttles (the part that actually matters)

Each API client owns its own limiter. These are ceilings from `03`; treat them as hard.

| Upstream | Rate limit to enforce | Concurrency | Timeout | Retries |
|----------|----------------------|-------------|---------|---------|
| OpenAlex | 10 req/s | 4 | 10 s | 3, exponential + jitter |
| Crossref — single DOI | 8 req/s (below the 10 ceiling) | **3** | 10 s | 3 |
| Crossref — list query | **2 req/s** (below the 3 ceiling) | **3** (shared with above) | 15 s | 2 |
| Semantic Scholar | **1 req/s** | 1 | 15 s | 2 |
| DOAJ | 5 req/s | 2 | 10 s | 2 |

**Implementation requirements:**

1. **Distributed limiter, not per-process.** Two workers each politely doing 8 req/s is 16 req/s
   at Crossref, which is a violation. Use a Redis token bucket shared by all workers.
2. **Deliberately run below the published ceiling** (8 not 10, 2 not 3). Clock skew and burst
   alignment will otherwise cross the line occasionally, and the penalty is being throttled
   exactly when you're busiest.
3. **One semaphore per upstream, sized to the concurrency column.** Crossref's 3-concurrent
   limit applies across *all* request types, so single-DOI and list queries share one semaphore.
4. **Backoff with jitter.** Without jitter, all your retries collide again at the same instant.
5. **Respect `Retry-After`** when an upstream sends it. It's not advisory.
6. **Never retry a 4xx** except 429. A 404 means the DOI doesn't exist; retrying three times
   just burns budget to learn the same thing.

---

## 5. L4 — The global budget guard

This is what stops one user's afternoon from consuming the whole day's OpenAlex allowance.

```python
# Redis counters, reset daily at 00:00 UTC
openalex:credits:2026-09-28        → integer, incremented by actual credit cost per call
openalex:credits:cap               → 100000
```

| Consumed | System behaviour |
|----------|-----------------|
| < 60% | Normal |
| 60% | Log a warning; admin page shows amber |
| **80%** | **Stop accepting new deep scans.** Depth-2 continues. Show honest messaging on the form |
| **92%** | **Pause all new traversal.** New submissions accepted but queued as `DEFERRED`; retraction checks still work from the local mirror |
| **98%** | Intake returns 503 `INTAKE_PAUSED` with a reset time |
| Rollover | Queue drains in FIFO order; `DEFERRED` jobs resume automatically |

**Per-job caps (independent of the global guard):**
- `MAX_NODES_PER_JOB = 5000` unique nodes → then `PARTIAL`
- `MAX_JOB_SECONDS = 600` → then `PARTIAL`
- `MAX_REFERENCES_PER_SUBMISSION = 300`

Crucially: **local-mirror checks never get paused.** Even at 100% of your OpenAlex budget, you
can still answer "is this DOI retracted" from your own MySQL table with zero external calls.
Degrade to that rather than to nothing. This is the payoff for making your own DB the system of
record (`03` §3).

---

## 6. The queue

| Property | Value |
|----------|-------|
| Broker | Redis |
| Library | RQ |
| Workers | 2 processes (1 on a free tier) |
| Lanes | `high` (depth-1 only / anonymous quick checks) · `default` (depth 2) · `low` (deep scans, re-checks, ingest) |
| Job timeout | 600 s |
| Result TTL | 24 h |
| Failed-job TTL | 7 days (so you can inspect failures) |
| Dedup | Idempotency key = `submission_id`; re-enqueue is a no-op |
| Max queue depth | 500 → beyond that, intake returns 503 |

**Why lanes:** a single 4-minute deep scan must not block twenty 20-second standard checks
behind it. With one worker and no lanes, that's exactly what happens, and your median user
waits four minutes for a check that takes forty seconds of work.

**Worker restart safety:** jobs must be resumable from their recorded `stage` (`04` §5). Free
hosting restarts containers without warning; a job that can't resume is a job that silently
disappears.

---

## 7. Caching

| Cache | Store | Key | TTL | Why |
|-------|-------|-----|-----|-----|
| Paper metadata | MySQL `paper` | DOI | forever | Bibliographic facts don't change |
| Citation edges | MySQL `citation` | (citing, cited) | forever | **The most valuable cache you have** |
| `is_retracted` flag | MySQL `paper` + `retraction_checked_at` | paper_id | 7 days | This one does change |
| DOI resolution | Redis | `doi_res:sha256(normalised_ref)` | 30 days | Same reference strings recur across users |
| Venue verdict | MySQL `venue_listing` | (venue, list) | 30 days | |
| Report JSON | Redis | `report:{id}` | 1 h | Report pages get refreshed repeatedly |
| Rendered PDF | Object storage / disk | `report:{id}:pdf` | 24 h | PDF generation is your most CPU-expensive op |

**Measure your cache hit rate on the citation graph and put it on the admin page.** It should
climb steadily as the corpus grows. If it doesn't, something is wrong with your upsert keys —
probably DOI normalisation, which is the usual culprit (case, `https://doi.org/` prefixes,
trailing whitespace). Normalise DOIs to lowercase, bare form, always, everywhere.

---

## 8. Capacity estimate (so you know what you're actually building for)

Assume the free-tier target: 1 small app instance, 1–2 workers, 40 references/submission average.

| Workload | Per submission | Standard depth-2 |
|----------|---------------|------------------|
| Wall time | 30–60 s | |
| OpenAlex credits (cold cache) | ~300–600 | |
| OpenAlex credits (warm cache) | ~50–150 | |
| Crossref calls | ~10–40 | Only DOI-less refs |
| MySQL writes | ~1,500 rows | Papers + citation edges |

**Daily ceilings:**

| Scenario | Submissions/day |
|----------|----------------|
| All depth-2, cold cache | ~200 |
| All depth-2, warm cache | ~700+ |
| All depth-3 pruned | ~65–200 |
| All depth-3 unpruned | ~12 ← **why pruning is mandatory, not an optimisation** |

Worker throughput, not credits, becomes the constraint once your cache is warm: 2 workers × 45 s
per job ≈ 3,800 jobs/day theoretical, realistically ~1,000. So: **credit-bound when cold,
worker-bound when warm.** Both are fine at student scale; neither is fine if you allow unpruned
depth-3.

---

## 9. Abuse prevention

| Threat | Control |
|--------|---------|
| Scraping your derived data via many small submissions | Per-IP + per-account quotas; the interesting data is upstream and free anyway, so the incentive is low |
| Using you as a free Crossref/OpenAlex proxy | Quotas; never expose a raw passthrough endpoint |
| Upload bomb (huge file, zip bomb, PDF bomb) | Nginx size cap; page-count cap on PDFs; extraction timeout; `12` §4 |
| Queue flooding | Max queue depth 503; per-IP submission limits |
| Registration spam | Email verification required before quotas increase; per-IP registration limit |
| Password spraying | Per-account login limits; CAPTCHA after N failures |
| Costly-endpoint abuse (PDF export, NL query) | Separate, tighter limits on each |
| Automated traffic | Optional CAPTCHA on anonymous submissions if abuse appears; don't add it pre-emptively |

Deliberately **not** doing: IP blocklists (whack-a-mole, blocks legitimate university NATs
where hundreds of students share one address — an important consideration for your actual user
base), and aggressive bot fingerprinting (high false-positive rate, privacy cost).

---

## 10. Load-shedding priority

When saturated, shed in this order — protect reading over writing, and protect the local mirror
above all:

1. Deep scans (queue them)
2. New anonymous submissions (503 with reset time)
3. PDF exports (queue them)
4. NL query console (429)
5. New registered submissions (queue)
6. **Never shed:** viewing existing reports, login, local-mirror retraction lookups, `/healthz`

The principle: someone reading a report they already generated must never be denied because
someone else is generating a new one.

---

## 11. Monitoring these controls

| Metric | Alert threshold |
|--------|----------------|
| OpenAlex credits consumed today | > 80% |
| Upstream 429 count | > 0 in an hour (means your limiter is misconfigured — this should be zero) |
| Queue depth | > 100 sustained 10 min |
| p95 job duration | > 180 s at depth 2 |
| Jobs ending `PARTIAL` | > 5% |
| Jobs ending `FAILED_*` | > 2% |
| Citation-cache hit rate | trending down |
| 429s served to users | spike (quota may be too tight, or you're being abused) |

**Any upstream 429 is your bug, not theirs.** You know their published limits; your limiter
should make violations impossible. Treat a single 429 as a defect to fix rather than a condition
to retry around.
