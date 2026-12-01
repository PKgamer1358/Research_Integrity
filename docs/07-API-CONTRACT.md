# 07 — API Contract

**Purpose:** every endpoint, its shape, and its failure modes. Hand this to the agent verbatim;
an unspecified API is an API that gets invented inconsistently across three sessions.

**Conventions**
- JSON in, JSON out, for everything under `/api/`. HTML pages are separate routes.
- Timestamps: ISO 8601 UTC with `Z`.
- IDs exposed to clients are opaque strings (ULID/UUID), **never** auto-increment integers —
  sequential IDs let anyone enumerate other people's reports.
- Every error uses the same envelope (§8).
- Every mutating endpoint requires CSRF (form posts) or a bearer token (future API clients).

---

## 1. Public / marketing routes (HTML)

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET | `/` | none | Landing page |
| GET | `/how-it-works` | none | Explains the six verdicts and the data sources — **this page is a trust asset, not filler** |
| GET | `/data-sources` | none | Attribution for RW / Crossref / OpenAlex / DOAJ / UGC-CARE, plus freshness timestamps |
| GET | `/privacy` | none | Privacy notice (DPDP requirement — see `12` §7) |
| GET | `/terms` | none | Terms of use |
| GET | `/healthz` | none | `{"status":"ok"|"degraded","checks":{...}}`; 503 if a dependency is down |

---

## 2. Submissions

### `POST /api/submissions`
Create a submission. Accepts either a file or pasted text — never both.

**Request** (multipart when a file is present, JSON otherwise)
```
multipart/form-data:
  file:        <PDF | TXT | BIB | RIS>   max 10 MB
  deep_scan:   "true" | "false"          default false
  csrf_token:  <token>

application/json:
  { "text": "<pasted references or manuscript text>",
    "format": "plain" | "bibtex" | "ris",
    "deep_scan": false }
```

**Response `202 Accepted`**
```json
{
  "submission_id": "01J8XQ2K7M4P9V",
  "status": "QUEUED",
  "poll_url": "/api/submissions/01J8XQ2K7M4P9V",
  "estimated_seconds": 45,
  "quota": { "remaining_today": 22, "deep_scans_remaining_today": 2 }
}
```

**Errors**
| Code | `error.code` | When |
|------|-------------|------|
| 400 | `EMPTY_INPUT` | No file and no text |
| 400 | `BOTH_INPUTS` | Both supplied |
| 400 | `UNSUPPORTED_FORMAT` | Extension/MIME/magic-byte check failed |
| 413 | `FILE_TOO_LARGE` | Over `MAX_UPLOAD_BYTES` — **rejected by Nginx before Flask reads it** |
| 422 | `TOO_MANY_REFERENCES` | Over `MAX_REFERENCES_PER_SUBMISSION` |
| 429 | `RATE_LIMITED` | Quota exhausted; includes `retry_after` |
| 451 | `MALWARE_DETECTED` | Scanner flagged the upload. Log it, alert admin, do not describe internals to the client |
| 503 | `INTAKE_PAUSED` | Global credit guard tripped; includes `retry_after` |

### `GET /api/submissions/{id}`
Poll for progress. **Owner-only** (or session-scoped token for anonymous submissions).

```json
{
  "submission_id": "01J8XQ2K7M4P9V",
  "status": "TRAVERSING",
  "stage": 4,
  "stage_label": "Checking citation chains",
  "progress_pct": 62,
  "status_detail": "Expanded 1,240 of ~1,800 nodes",
  "references_total": 41,
  "references_processed": 41,
  "created_at": "2026-09-28T10:14:02Z",
  "report_url": null
}
```

Terminal statuses: `COMPLETE` (with `report_url`), `PARTIAL` (with `report_url` **and**
`partial_reason`), `FAILED_EXTRACTION`, `FAILED_SCORING`, `DEFERRED` (with `resume_estimate`).

**Polling policy:** client polls every 2 s for the first 30 s, then every 5 s, giving up at
10 minutes with a "we'll email you" message. Return a `Retry-After` header so the client
doesn't have to guess.

### `DELETE /api/submissions/{id}`
User-initiated deletion. Removes the submission, its report, and its Mongo payloads. Returns
`204`. Required for DPDP erasure rights — see `12` §7.

---

## 3. Reports

### `GET /api/reports/{id}`
```json
{
  "report_id": "01J8XR5B2C8D1F",
  "submission_id": "01J8XQ2K7M4P9V",
  "created_at": "2026-09-28T10:15:40Z",
  "is_partial": false,
  "max_depth_used": 2,
  "risk": {
    "score": 34.2,
    "band": "Moderate",
    "breakdown": {
      "retracted_direct": 1, "concern": 0, "venue_flagged": 3,
      "chain_risk_mean": 0.22, "unverifiable": 4, "clean": 33
    }
  },
  "data_as_of": {
    "retraction_watch_pulled_at": "2026-09-28T04:00:00Z",
    "ugc_care_list_updated_at": "2026-09-01",
    "doaj_mirror_updated_at": "2026-09-01",
    "staleness_warning": null
  },
  "counts": { "references_total": 41 },
  "items_url": "/api/reports/01J8XR5B2C8D1F/items"
}
```

### `GET /api/reports/{id}/items?verdict=&page=&per_page=`
Paginated (default 50, max 200). Filterable by verdict.

```json
{
  "page": 1, "per_page": 50, "total": 41,
  "items": [
    {
      "item_seq": 7,
      "raw_reference": "Smith J, Doe A. Novel biomarker for X. J Predatory Sci. 2019;4(2):100-110.",
      "verdict": "VENUE_FLAG",
      "all_flags": ["VENUE_FLAG", "CHAIN_RISK"],
      "match": { "method": "doi_exact", "confidence": 1.0,
                 "doi": "10.1234/jps.2019.0042", "title": "Novel biomarker for X" },
      "retraction": null,
      "venue": { "name": "J Predatory Sci", "ugc_care": "NOT_LISTED",
                 "doaj": "NOT_LISTED", "checked_date": "2026-09-01" },
      "chain": { "retracted_d1": 3, "retracted_d2": 0, "retracted_d3": 2,
                 "total_d1": 38, "normalised_risk": 1.0,
                 "examples": [ {"doi":"10.1/abc","title":"…","depth":1} ] },
      "sources": { "retraction_watch": {...}, "openalex": {...}, "crossref": {...} },
      "disagreement": false,
      "explanation": "Not retracted, but published in a venue not listed in UGC-CARE or DOAJ, and cites 3 retracted papers directly."
    }
  ]
}
```

`explanation` is generated server-side from the verdict + numbers via templates — **not** by an
LLM. It must be deterministic and auditable; a generated sentence that occasionally
hallucinates a retraction reason would be a serious defect in a trust product.

### `GET /api/reports/{id}/export?format=pdf|csv|json`
Returns the report as a file. PDF is the one real users will actually use (attaching to a
supervisor email). CSV for spreadsheet workflows. Rate-limit this separately — PDF generation
is the most CPU-expensive endpoint you have.

### `GET /api/reports/{id}/chain/{item_seq}`
The citation-chain subgraph for one reference, for the visualisation:
```json
{ "nodes": [ {"id":"n1","doi":"…","title":"…","depth":0,"retracted":false}, … ],
  "edges": [ {"from":"n1","to":"n2"}, … ],
  "truncated": false }
```
Cap at 200 nodes for rendering; set `truncated: true` beyond that.

---

## 4. Natural-language query console (the Dynamic SQL demo)

### `POST /api/query`
Authenticated. Heavily rate-limited (10/hour/user).

**Request**
```json
{ "question": "show me retracted papers from 2023 in journals not on UGC-CARE" }
```

**Response**
```json
{
  "interpreted": {
    "intent": "list_papers",
    "filters": [
      {"field":"retracted","op":"=","value":true},
      {"field":"year","op":"=","value":2023},
      {"field":"ugc_care","op":"=","value":"NOT_LISTED"}
    ],
    "unrecognised_terms": []
  },
  "sql": "SELECT p.title, p.doi, p.pub_year, v.name FROM paper p JOIN venue v ON … WHERE p.is_retracted = %s AND p.pub_year = %s AND vl.status = %s ORDER BY p.pub_year DESC LIMIT 100",
  "parameters": [true, 2023, "NOT_LISTED"],
  "rows": [ … ],
  "row_count": 17,
  "truncated": false
}
```

**Non-negotiables for this endpoint**
- `sql` and `parameters` are returned **separately**. This is both the educational feature and
  visible proof that values are bound, not interpolated.
- Read-only. The DB connection used here holds `ric_reader`, not `ric_app` — so even a logic
  bug cannot write.
- Hard `LIMIT` the user cannot override.
- Unrecognised terms are reported, not guessed. Silently ignoring half the question and
  returning confident results is worse than saying "I didn't understand 'high-impact'".
- 400 `UNPARSEABLE_QUESTION` when nothing maps; return the list of supported fields to help
  the user retry.

---

## 5. Auth

| Method | Path | Notes |
|--------|------|-------|
| POST | `/api/auth/register` | Email + password. Sends verification mail. **Never reveal whether an email is already registered** — return the same response either way |
| GET | `/verify/{token}` | Single-use, 24 h expiry |
| POST | `/api/auth/login` | Rate-limited per IP **and** per account (see `11` §3) |
| POST | `/api/auth/logout` | Invalidates session |
| POST | `/api/auth/password-reset-request` | Always returns 200 regardless of whether the account exists |
| POST | `/api/auth/password-reset` | Single-use token, 1 h expiry, invalidates all sessions on success |
| GET | `/api/me` | Current user + quota state |
| DELETE | `/api/me` | Account deletion — cascades to submissions and reports (DPDP) |

---

## 6. Admin (role `ric_admin`, separate auth check on every route)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/admin/health` | Credit consumption today, queue depth, data freshness, error rate |
| GET | `/admin/review-queue` | Low-confidence matches awaiting human confirmation |
| POST | `/admin/review-queue/{id}` | Confirm or reject a match → updates the item and the paper record |
| POST | `/admin/ingest/retraction-watch` | Trigger the RW pull manually |
| POST | `/admin/ingest/ugc-care` | Upload a refreshed UGC-CARE file |
| GET | `/admin/audit?user=&from=&to=` | Read the audit log |

Admin routes must be behind an explicit role check on **every** route, not just a hidden URL.
"Nobody knows the path" is not access control.

---

## 7. Rate-limit headers (on every `/api/` response)

```
X-RateLimit-Limit:      25
X-RateLimit-Remaining:  22
X-RateLimit-Reset:      1759056000
Retry-After:            3600          (on 429 only)
```

---

## 8. Error envelope (identical everywhere)

```json
{
  "error": {
    "code": "RATE_LIMITED",
    "message": "Daily submission limit reached.",
    "detail": "You have used 25 of 25 submissions today. Limit resets at 00:00 UTC.",
    "retry_after": 3600,
    "request_id": "01J8XS9F3K2M7N"
  }
}
```

- `message` is safe to show the user verbatim.
- `detail` is human-readable and specific — never a stack trace, never a SQL error, never an
  internal path or hostname.
- `request_id` is logged server-side so a user can report a problem and you can find it.
- **Never** leak: SQL text on error, upstream API keys, file paths, library versions,
  whether an email exists in the system.

---

## 9. Status code discipline

| Code | Use for |
|------|---------|
| 200 | Successful read |
| 202 | Work accepted and queued (submissions) |
| 204 | Successful delete |
| 400 | Malformed request |
| 401 | Not authenticated |
| 403 | Authenticated but not authorised (someone else's report) |
| 404 | Not found **or** not yours — return 404, not 403, for other users' resources so the API doesn't confirm existence |
| 409 | Conflict (duplicate submission of an in-flight job) |
| 413 | Payload too large |
| 422 | Semantically invalid (too many references) |
| 429 | Rate limited |
| 451 | Malware detected |
| 503 | Dependency down or intake paused |

The 404-instead-of-403 rule for other users' resources is a small thing that closes a real
enumeration leak. Apply it consistently.
