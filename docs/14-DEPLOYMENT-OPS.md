# 14 — Deployment and Operations

**Purpose:** getting this online and keeping it there at the lowest possible cost, with real
2026 numbers rather than outdated blog advice.

---

## 1. What this app actually needs

| Component | Minimum | Comfortable | Notes |
|-----------|---------|-------------|-------|
| App (Flask + Gunicorn) | 512 MB RAM | 1 GB | 2 workers |
| RQ workers | 512 MB | 1 GB | 1–2 processes |
| MySQL 8 | 1 GB | 2 GB | Recursive CTEs on a growing citation table |
| MongoDB | 512 MB | 1 GB | Write-mostly, small working set |
| Redis | 128 MB | 256 MB | Cache + queue + rate limits |
| **Total v1** | **~2.5 GB** | ~5 GB | |
| GROBID (v2 only) | **+4 GB** | +6 GB | Documented: 2 GB header-only, 3 GB citations, 4 GB full structure |

The GROBID line is why hosting choice and extraction strategy are linked. Plan for v1 without it.

---

## 2. Hosting options, with current numbers

### Option A — Oracle Cloud Always Free (recommended for the SaaS path)

**Caveat, verified September 2026: Oracle quietly halved the Always Free ARM allocation** from
4 OCPU / 24 GB to **2 OCPU / 12 GB**. Still comfortably the most generous free tier available,
and still enough for everything including GROBID.

| Pros | Cons |
|------|------|
| 12 GB RAM free, indefinitely — fits the whole stack **plus GROBID** | "Out of capacity" errors when creating ARM instances in popular regions; may take retries |
| Full root VM — install anything | You manage the OS, patches, TLS, backups yourself |
| No sleep/idle shutdown | Requires a card for identity verification |
| Free egress allowance is generous | ARM architecture — check any wheel you install |

**Verdict:** best value by a wide margin if you're willing to do sysadmin work. Docker Compose
the whole stack on one VM.

### Option B — Render / Railway free-or-cheap tiers

| Pros | Cons |
|------|------|
| Deploy from git, TLS automatic, no sysadmin | Free web services sleep on idle → first request after sleep is very slow |
| Managed Postgres available | **Free tiers give ~512 MB RAM — GROBID is impossible** |
| Good DX for a student team | Managed MySQL is often not on the free tier; you may need to run it elsewhere |
| | Background workers usually need a paid tier |

**Verdict:** fastest to get running, fine for the course demo, will cost ~$7–15/month once you
need a worker and a real database.

### Option C — Hybrid (pragmatic middle)

App + worker on Render/Railway; MySQL on a free managed tier or the Oracle VM; MongoDB Atlas
free M0 (512 MB); Redis on Upstash free tier.

| Pros | Cons |
|------|------|
| Each piece on something suited to it | Four dashboards, four failure modes |
| Mostly free | Cross-provider latency; more config surface |

### Recommendation

- **For the course demo:** run everything locally via Docker Compose. Demo from a laptop. Zero
  cost, zero deployment risk during the week that matters.
- **For the deployed SaaS:** Oracle Always Free VM, single Docker Compose stack, Cloudflare in
  front for TLS and basic protection. Budget ₹0–900/year (domain only).
- **Do not** put the viva demo on a free tier that sleeps. A 40-second cold start while the
  examiner watches is an avoidable own goal.

---

## 3. Deployment topology (single VM, Docker Compose)

```
Internet → Cloudflare (DNS, TLS, caching, basic DDoS)
              ↓
         Nginx (host or container)
          ├── /static → served directly
          └── /       → gunicorn:8000
                          ↓
  ┌──────────────────────────────────────────────┐
  │ docker compose                               │
  │  web      gunicorn -w 2 -b :8000 app:create  │
  │  worker   rq worker high default low          │
  │  scheduler rq-scheduler (daily ingest jobs)   │
  │  mysql    8.0, named volume                   │
  │  mongo    6,   named volume                   │
  │  redis    7,   appendonly yes                 │
  └──────────────────────────────────────────────┘
```

**Non-obvious but important:**
- MySQL and Mongo data live on **named volumes**, never inside the container. A `docker compose
  down` that deletes your database is a classic and unrecoverable mistake.
- Redis with `appendonly yes` — otherwise a restart loses your queue.
- The quarantine upload directory is a bind mount with `noexec`, and it is **not** under any
  Nginx-served path.
- One `docker-compose.yml` for local dev and one override for production. Don't maintain two
  divergent files.

---

## 4. Configuration and secrets

| Environment | Secret storage |
|-------------|---------------|
| Local | `.env` file, gitignored, values from `.env.example` |
| Production (VM) | `.env` outside the repo, permissions `600`, owned by the deploy user |
| Production (PaaS) | Platform secret manager / environment variables UI |

Rules: app validates all required config at startup and **refuses to boot** if anything is
missing; no secret ever in the image; rebuild doesn't require re-entering secrets; every key
rotated before the first public user.

---

## 5. Database operations

### Migrations
```
1. Back up first (always, even for an "obviously safe" migration)
2. Apply forward-only numbered migrations
3. Record in schema_migrations
4. Verify with a smoke test
5. Never edit an applied migration — write a new one
```

Migrations run as `ric_admin`; the app runs as `ric_web` (`05` §11). The app user having DDL
rights is how a compromised app becomes a dropped database.

### Backups

| What | How | Frequency | Retention |
|------|-----|-----------|-----------|
| MySQL | `mysqldump --single-transaction` → gzip | Daily | 7 daily + 4 weekly |
| MongoDB | `mongodump` | Weekly | 4 weeks |
| Redis | RDB snapshot | Daily | 3 days (it's a cache; low value) |
| Uploads | **None — deliberately.** Deleted within 24 h | — | — |

**Store backups off the VM.** A backup on the same disk as the database protects you from
exactly one failure mode (accidental `DELETE`) and none of the others.

**Test the restore.** Write it down as a task with a date. An untested backup is a belief, not a
backup — restore into a scratch database and run the smoke tests against it. Do this once before
launch and once a term.

### The seed pipeline
```
1. Run migrations
2. Seed roles and enums
3. Ingest Retraction Watch CSV          (~1 min, large)
4. Ingest DOAJ journal list
5. Ingest UGC-CARE list (manual file)
6. Optional: warm the cache with common papers in your field
```
Make it one idempotent command (`make seed`). A teammate should be able to go from empty DB to
working app without asking anyone how.

---

## 6. Scheduled jobs

| Job | Schedule | Failure behaviour |
|-----|----------|-------------------|
| RW CSV pull + ingest | Daily 04:00 UTC | Retry once; alert on second failure; **serve the existing mirror and show a staleness banner** |
| `is_retracted` TTL refresh | Daily | Best-effort |
| Recompute flagged reports | Daily, after ingest | Log failures per report, don't abort the batch |
| Retraction alert emails | Daily, after recompute | Retry queue |
| Upload purge (>24 h) | Hourly | Alert if it fails — this is a privacy commitment, not a cleanup nicety |
| Report purge (>12 months) | Weekly | |
| DOAJ refresh | Monthly | |
| UGC-CARE staleness check | Weekly — warn if >90 days | Not automatic; there's no feed |
| Backup | Daily | **Alert loudly on failure** |

Every scheduled job writes a row recording start, end, outcome, and counts. "Did the ingest run
last night?" must be answerable from the admin page in five seconds.

---

## 7. Zero-downtime-ish deploys

At your scale, a few seconds of downtime is fine; **losing in-flight jobs is not.**

```
1. Announce maintenance if the migration is destructive
2. docker compose pull / build
3. Stop accepting NEW jobs (set a flag; intake returns 503 INTAKE_PAUSED)
4. Let in-flight jobs finish (or rely on stage-resumption — 04 §5)
5. Run migrations
6. Restart web, then workers
7. Clear the intake flag
8. Smoke test: /healthz, one submission end to end
9. Watch errors for 10 minutes
```

Backward-compatible migrations (add columns, don't rename or drop in the same release as the code
change) mean old and new code can coexist briefly — which is what makes a rolling restart safe.

---

## 8. Monitoring

| Signal | Tool | Alert |
|--------|------|-------|
| Uptime | Cloudflare / UptimeRobot free | Down > 2 min |
| Errors | Sentry free tier (**with scrubbing configured — `12` §7.2**) | New error type, or rate spike |
| Credit consumption | Redis counter → admin page | > 80% |
| Queue depth | Admin page | > 100 sustained |
| Data freshness | Admin page + report footers | RW mirror > 7 days |
| Disk usage | `df` in a cron check | > 80% |
| Backup success | Job log | Any failure |
| MySQL slow queries | `slow_query_log`, threshold 1 s | Any recursive CTE over 1 s |

Enable the MySQL slow query log from day one. When traversal gets slow at 500k citation rows,
you'll want the evidence rather than a guess — and the before/after is good report material.

---

## 9. Runbook (keep in the repo, one page)

| Symptom | First checks | Likely cause | Fix |
|---------|-------------|--------------|-----|
| Site down | `/healthz`, `docker compose ps` | Container died, disk full | Restart; check disk |
| All jobs stuck in QUEUED | Worker running? Redis up? | Worker crashed | Restart worker; check its logs |
| Jobs failing at TRAVERSING | Credit counter | Budget exhausted | Expected — verify guard behaviour, wait for rollover |
| Upstream 429s appearing | Limiter config, worker count | Distributed limiter misconfigured | Fix the limiter. **This is always your bug** |
| Reports slow to load | Slow query log | Missing index, cold cache | Check `EXPLAIN` |
| Disk full | `du -sh` on volumes, quarantine dir | Upload purge failed | Run purge; fix the job |
| Stale retraction data | Ingest job log | `git pull` failed | Run manually; check network/permissions |
| Extraction failing for everyone | Recent deploy? | PyMuPDF/dependency change | Roll back |
| Emails not sending | Provider dashboard | Quota or domain verification | Check sender reputation |

---

## 10. Cost summary

| Item | Course project | Deployed SaaS (low traffic) |
|------|---------------|----------------------------|
| Compute | ₹0 (local) | ₹0 (Oracle Always Free) or ~₹600–1,200/mo (PaaS) |
| Databases | ₹0 (local Docker) | ₹0 (self-hosted on the same VM) |
| Redis | ₹0 | ₹0 (same VM, or Upstash free) |
| All data APIs | ₹0 | ₹0 (OpenAlex/Crossref/DOAJ/S2 free tiers) |
| Domain | ₹0 | ~₹500–900/year |
| TLS | ₹0 | ₹0 (Cloudflare / Let's Encrypt) |
| Email | ₹0 | ₹0 (free tier, few hundred/month) |
| Error tracking | ₹0 | ₹0 (Sentry free) |
| **Total** | **₹0** | **~₹500–900/year** on the Oracle path |

The genuinely free path exists and is viable. The thing that would actually cost money at scale
is OpenAlex credits — and the answer there is the free CC0 data snapshot (`03` §5), not a paid
tier.

---

## 11. Pre-launch deployment checklist

- [ ] `DEBUG = False`; no secrets in the image or repo
- [ ] HTTPS with valid cert; HTTP redirects; HSTS
- [ ] All security headers present (`12` §8)
- [ ] App connects as `ric_web`, not root — verified by attempting a `DROP`
- [ ] Migrations applied; `schema_migrations` correct
- [ ] Seed data loaded; row counts verified against sources
- [ ] **Backup taken and a restore tested**
- [ ] All scheduled jobs registered and each run once manually
- [ ] Upload purge verified on disk
- [ ] `/healthz` green; returns 503 when a dependency is stopped (test it)
- [ ] Sentry receiving events **with scrubbing verified** via a deliberate test exception
- [ ] Rate limits verified from an external IP
- [ ] Credit guard tested by lowering the cap temporarily
- [ ] Privacy notice, terms, and data-sources pages live and accurate
- [ ] Full manual test script passes (`13` §11)
- [ ] Rollback procedure written and understood by all three of you
