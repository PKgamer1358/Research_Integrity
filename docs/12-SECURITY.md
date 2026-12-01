# 12 — Security Specification

**Read this one yourself, line by line, and review the code that implements it.** Every other
document describes features; this one describes what stops your users being harmed. It is also
the document an AI agent is least reliable at implementing unprompted — generated code
routinely ships upload endpoints with no magic-byte check, sessions without `Secure` flags, and
f-string SQL.

**What makes this app higher-risk than a typical student project:** it accepts arbitrary files
from the public internet, and those files are **unpublished academic manuscripts** — some of
the most sensitive documents its users own. A leak here isn't an inconvenience; it's someone's
unpublished work and possibly their priority claim.

---

## 1. Threat model

| # | Threat | Actor | Impact | Priority |
|---|--------|-------|--------|----------|
| T1 | Malicious file upload → RCE or persistent malware hosting | Anonymous attacker | Total compromise | **Critical** |
| T2 | SQL injection via the NL→SQL module | Any user | DB read/write, data theft | **Critical** |
| T3 | IDOR — reading another user's report by changing an ID | Authenticated user | Manuscript disclosure | **Critical** |
| T4 | Secrets leaked via git, logs, or error pages | Accident | Upstream key abuse, DB access | **Critical** |
| T5 | Stored XSS via reference text or paper titles rendered into HTML | Any user | Session theft | High |
| T6 | Manuscript content leaked through logs / analytics / error trackers | Accident | Confidentiality breach | High |
| T7 | Credential stuffing / password spraying | Automated | Account takeover | High |
| T8 | SSRF — attacker-supplied URL fetched by the server | Any user | Internal network access | High |
| T9 | CSRF on state-changing actions | Any site | Unwanted deletions | Medium |
| T10 | Path traversal via uploaded filename | Attacker | Arbitrary file write | High |
| T11 | Zip/PDF bomb → resource exhaustion | Attacker | Availability | Medium |
| T12 | Session fixation / hijacking | Attacker | Account access | Medium |
| T13 | Enumeration of registered emails | Attacker | Targeted phishing | Medium |
| T14 | Insider/teammate access to production manuscripts | Team | Confidentiality | Medium |

---

## 2. Authentication

| Control | Requirement |
|---------|-------------|
| Password hashing | bcrypt, **cost ≥ 12** (argon2id preferred if you're free to choose). Never MD5/SHA-any, never unsalted |
| Password policy | Minimum 12 characters. **No composition rules** (no "must contain a symbol") — length beats character classes. Check against a common-password list |
| Storage | Hash only. Never log, never email, never store a recoverable form |
| Email verification | Required before quota increases. Single-use token, 24 h expiry |
| Password reset | Single-use token, 1 h expiry, **invalidate all sessions on success** |
| Enumeration resistance | Register / reset / login return identical responses whether or not the account exists (`07` §5) |
| Login throttling | Per-IP **and** per-account (`11` §3.1). Exponential delay + CAPTCHA after N; **never permanent lockout** |
| Session cookie | `HttpOnly`, `Secure`, `SameSite=Lax`, signed, no user data in the cookie body |
| Session rotation | New session ID on login **and** on privilege change — prevents fixation |
| Session lifetime | 7 days idle timeout, 30 days absolute |
| Logout | Server-side invalidation, not just clearing the cookie |
| MFA | Not in v1. Required before any institutional/admin account holds others' data |

---

## 3. Authorisation

**The rule:** every single data access is scoped by owner at the query level, not filtered after
retrieval.

```python
# WRONG — fetches anyone's report, then hopes the template hides it
report = repo.get_report(report_id)
if report.user_id != current_user.id:
    abort(403)

# RIGHT — ownership is part of the query; a mistake returns nothing rather than someone's data
report = repo.get_report_for_user(report_id, current_user.id)
if report is None:
    abort(404)
```

| Control | Requirement |
|---------|-------------|
| Object IDs | ULID/UUID, never sequential integers — sequential IDs invite enumeration |
| Ownership check | In the SQL `WHERE`, on every read and write |
| Not-yours responses | Return **404, not 403** — don't confirm existence |
| Anonymous reports | Unguessable token in the URL, 7-day expiry, session-bound |
| Admin routes | Explicit role check on **every** route. An obscure path is not access control |
| DB-level defence | `v_user_reports` view + app connecting as `ric_web` (role `ric_app`) |
| NL query console | Runs on a **separate read-only connection** (`ric_reader`) — a logic bug there cannot write |

---

## 4. File upload (T1, T10, T11 — the highest-risk code in the project)

Validate in this order. Each step must pass before the next runs.

```
1. SIZE     — Nginx client_max_body_size 10m rejects before Flask reads. Re-check in Flask.
2. EXTENSION— allowlist only: .pdf .txt .bib .ris    (allowlist, never blocklist)
3. MIME     — declared Content-Type must match the extension
4. MAGIC    — python-magic on the first bytes must confirm the real type.
              A .pdf whose magic bytes aren't %PDF- is rejected. This is the check that
              catches a renamed executable; the other three do not.
5. STRUCTURE— PDF: page count ≤ 100; opens without error in PyMuPDF; reject encrypted PDFs
6. MALWARE  — ClamAV scan (see below)
7. STORE    — generated UUID filename, no user input in the path, in a directory that is
              NOT web-served and NOT executable
8. PROCESS  — extraction in a subprocess with a hard timeout (30 s) and a memory cap
9. DELETE   — remove the original file as soon as references are extracted (target: < 60 s)
```

### Rules with no exceptions

- **The user's filename never touches the filesystem.** Not sanitised, not escaped — not used.
  Generate a UUID, store the original name as a string in the DB for display only. This kills
  T10 completely rather than trying to filter `../`.
- **Uploads are never stored under a web-served path.** If a directory can be requested over
  HTTP, an uploaded file in it can be served — that's how you become a malware host.
- **The upload directory is mounted `noexec`** where the platform allows it.
- **Extraction runs in a subprocess with a timeout.** PyMuPDF on a malformed PDF can hang or
  consume unbounded memory. An in-process hang takes the worker with it.
- **Reject encrypted/password-protected PDFs** with a clear message rather than attempting them.

### Malware scanning

ClamAV via `clamd` is the free option. If it won't fit your memory budget, the honest fallback is:
strict magic-byte validation + subprocess isolation + 24-hour deletion + **not storing files at
all beyond extraction**. Document which you chose in `DECISIONS.md` — an undocumented gap is
worse than a documented limitation.

Never write your own malware detection heuristics.

---

## 5. Secrets management (T4)

| Rule | Detail |
|------|--------|
| Never in git | `.gitignore` before commit #1. `.env.example` with names only |
| Never in a prompt | A key pasted into an AI chat is compromised. Rotate it |
| Never in logs | Redact `api_key`, `password`, `token`, `Authorization` at the logger level, not at call sites |
| Never in error pages | `DEBUG = False` in production, always. Flask's debug traceback page shows environment variables and offers an interactive console |
| Never in screenshots | Watch this when preparing your report and viva slides |
| Rotation | Rotate every credential before going public, and any time one may have been exposed |
| Pre-commit scanning | `gitleaks` or `detect-secrets` hook |
| Startup validation | The app **refuses to boot** if a required secret is missing. No silent default `SECRET_KEY` |

If a secret does leak into git history, rotating the key is the fix. Rewriting history is
optional; assuming the old key is dead is not.

---

## 6. Injection (T2, T5, T8)

### SQL (T2)
- Every value is a **bound parameter**. No f-strings, no `%` formatting, no `.format()`, no
  string concatenation into SQL — anywhere, ever.
- Identifiers in dynamic SQL come from a **hard-coded allowlist dict** (`05` §10). User input
  chooses a key; it never supplies an identifier.
- Operators from an allowlisted set.
- The NL console's connection is read-only (`ric_reader`).
- Stored procedures called with bound parameters too.

**Review instruction:** grep the codebase for `f"SELECT`, `f"INSERT`, `+ " WHERE"`, `%s" %`,
`.format(` near SQL. Any hit is a bug until proven otherwise.

### XSS (T5)
Reference strings and paper titles are **attacker-controlled text** — a user can paste anything
as a "reference", and it gets rendered on the report page.

- Jinja2 autoescaping stays **on**. Never use `|safe` on any field derived from user input or
  upstream API data.
- No `innerHTML` with dynamic data in JS — use `textContent`.
- Content-Security-Policy header (§8) as defence in depth.
- Upstream API data is untrusted too: a paper title in OpenAlex can contain markup.

### SSRF (T8)
- The app fetches **only hard-coded upstream hosts**. There is no endpoint that takes a URL from
  a user and fetches it.
- If you ever add "import from URL", you need a scheme allowlist, DNS resolution checks against
  private ranges (169.254.x, 127.x, 10.x, 172.16–31.x, 192.168.x), no redirect following, and a
  timeout. Easier: don't add it.

---

## 7. Data protection and privacy (T6, T14, DPDP)

### 7.1 Data inventory — know what you hold

| Data | Sensitivity | Retention | Where |
|------|-------------|-----------|-------|
| Uploaded manuscript file | **Highest** | **24 h max, deleted right after extraction** | Quarantine dir, then gone |
| Extracted reference strings | Medium | 12 months with the report | MySQL |
| Report contents | Medium | 12 months | MySQL |
| Raw API responses | Low (public data) | 90 days | MongoDB |
| Email address | Personal data | Until account deletion | MySQL |
| Password hash | Credential | Until deletion | MySQL |
| IP addresses | Personal data | **Hashed**; logs 1 year (DPDP expects ≥1 yr security logs) | Redis/logs |
| Audit log | Medium | 1 year | MySQL |

**Design consequence:** because uploads are deleted within 24 hours and manuscripts are never
retained, the worst-case impact of a breach drops enormously. This is the single highest-leverage
security decision in the project, and it's a product decision, not a technical control.

### 7.2 What must never be logged
Manuscript text · full reference strings at INFO level · email addresses in application logs ·
raw IPs (hash them) · API keys · session tokens · password reset tokens.

**Check your error tracker specifically.** Sentry captures local variables on exceptions by
default — which means a crash inside the extractor can ship manuscript text to a third party.
Configure scrubbing before you enable it, not after.

### 7.3 India's DPDP Act 2023 + DPDP Rules 2025

The Rules were notified in November 2025 with a phased rollout; **full substantive compliance
lands 14 May 2027**, so you are building inside the runway rather than retrofitting later. What
applies to you as a Data Fiduciary:

| Obligation | What to build |
|------------|---------------|
| **Standalone, plain-language notice** | A privacy notice that itemises exactly what you collect and why. Generic boilerplate is explicitly insufficient. Link it on the submission form, not only in the footer |
| **Consent by clear affirmative action** | Unticked checkbox for optional things (alerts). No pre-ticked consent, no bundling |
| **Easy withdrawal** | One-click unsubscribe; account deletion in `/account` |
| **Purpose limitation** | Delete when the purpose is served — hence 24 h uploads, 12 month reports |
| **Breach notification** | Notify affected users without delay **and** the Data Protection Board **within 72 hours**. Have a written procedure before you need it (§10) |
| **Data-subject requests** | Access, correction, erasure — respond within **90 days**. Build `/account` export + delete so this is self-service, not a manual scramble |
| **Security logs** | Retain for **at least one year** |
| **Grievance contact** | Publish a named contact point prominently. Use the project email |
| **Children's data** | Processing a minor's data needs **verifiable parental consent**, and targeted advertising/profiling of minors is prohibited |

**The children's-data point is a real issue for you, not a hypothetical.** Your primary users are
students, and some undergraduates are 17. You have three options: (a) state in your terms that
the service is for users 18+ and don't knowingly process minors' data, (b) build verifiable
parental consent (disproportionate for this project), or (c) collect no personal data at all
from unverified users. **Recommendation: (a) plus not collecting date of birth at all** — you
don't need it, and not collecting it is better than storing it. Record this decision explicitly.

Penalties run to ₹250 crore, which is not a realistic exposure for a student project, but the
obligations are cheap to meet now and expensive to bolt on later.

### 7.4 Team access discipline (T14)
- Production DB credentials known to **one** person, stored in the host's secret manager.
- Nobody queries production manuscripts or reference data out of curiosity. Debug against
  synthetic or your own data.
- Any production data access is logged in `audit_log` — including yours.

---

## 8. Transport and HTTP headers

| Header | Value |
|--------|-------|
| HTTPS | Enforced. HTTP → 301 to HTTPS. TLS 1.2 minimum |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` |
| `Content-Security-Policy` | `default-src 'self'; script-src 'self' cdnjs.cloudflare.com; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'` |
| `X-Content-Type-Options` | `nosniff` |
| `X-Frame-Options` | `DENY` |
| `Referrer-Policy` | `strict-origin-when-cross-origin` |
| `Permissions-Policy` | `geolocation=(), camera=(), microphone=()` |
| `Cache-Control` on report pages | `private, no-store` — reports must not sit in shared caches |

Note `object-src 'none'` — this matters specifically because you handle PDFs and must never
embed one for inline rendering.

---

## 9. Dependency and supply-chain hygiene

- Pin every dependency with `==`.
- `pip-audit` (or Dependabot) in CI; review advisories weekly.
- **Review every package an agent adds.** "I installed `pdf-utils-pro` for this" is how you get
  a typosquatted package. Check download counts, repo activity, and maintainer.
- Keep the dependency count deliberately low. Every package is code you're trusting with your
  users' manuscripts.
- Never `pip install` from a URL or a Git branch in production.

---

## 10. Incident response (write it before you need it)

A one-page runbook in the repo:

```
1. CONTAIN     Take the app offline (maintenance page) if a breach is active.
               Rotate all credentials immediately.
2. ASSESS      What data? How many users? When did it start? Read the audit log.
3. PRESERVE    Snapshot logs and DB state before changing anything.
4. NOTIFY      Affected users without delay. Data Protection Board within 72 hours.
               Prepare the notice text in advance so you're not drafting under pressure.
5. REMEDIATE   Fix root cause. Verify. Redeploy.
6. DOCUMENT    Written post-mortem: timeline, cause, fix, prevention.
```

Name the person who owns step 4 now. In an actual incident, the 72-hour clock runs while people
argue about who sends the email.

---

## 11. Pre-launch security checklist

Nothing goes public until every box is ticked by a human who tested it.

**Auth & session**
- [ ] bcrypt cost ≥ 12 verified in code
- [ ] Session cookie has `HttpOnly`, `Secure`, `SameSite`
- [ ] Session ID rotates on login
- [ ] Reset tokens single-use and expiring; sessions invalidated on reset
- [ ] Login limited per-IP **and** per-account
- [ ] Register/reset/login don't reveal whether an email exists

**Authorisation**
- [ ] Tried fetching another user's report by ID → got 404
- [ ] Tried an admin route as a normal user → denied
- [ ] IDs are ULID/UUID, not sequential
- [ ] Ownership is in the SQL `WHERE`, verified by reading the repository code

**Upload**
- [ ] Oversized file rejected by Nginx
- [ ] Renamed `.exe` → `.pdf` rejected by magic-byte check (**test this specifically**)
- [ ] Filename `../../etc/passwd` has no effect (filename unused)
- [ ] Upload dir not reachable over HTTP (tested by URL)
- [ ] Extraction subprocess times out on a malformed PDF
- [ ] File deleted after extraction (verified on disk)
- [ ] Encrypted PDF rejected cleanly

**Injection**
- [ ] Grepped for f-string/format/concatenated SQL → zero hits
- [ ] NL console with `'; DROP TABLE paper; --` → parameterised, harmless
- [ ] NL console connection cannot write (tested)
- [ ] `<script>alert(1)</script>` as a reference renders escaped
- [ ] No `|safe` on user- or API-derived fields

**Secrets & config**
- [ ] `DEBUG = False` in production
- [ ] No secrets in git history
- [ ] App refuses to start without `SECRET_KEY`
- [ ] Log output inspected for keys, emails, manuscript text
- [ ] Sentry scrubbing configured and verified with a test exception

**Infra**
- [ ] HTTPS enforced; HSTS present
- [ ] All headers from §8 present (check with an online header scanner)
- [ ] App DB user cannot `DROP` (tested)
- [ ] Backups exist **and a restore has been performed**
- [ ] `/healthz` doesn't leak versions or internal hostnames

**Privacy**
- [ ] Privacy notice published and accurate — it describes what the code actually does
- [ ] Account delete removes MySQL + MongoDB + files (verified)
- [ ] Data export works
- [ ] Retention jobs run and were tested against a copy
- [ ] Terms state 18+ (per §7.3 decision)

---

## 12. What you are explicitly not doing in v1 (documented gaps)

| Not doing | Why acceptable now | Trigger to revisit |
|-----------|-------------------|--------------------|
| MFA | Single-user accounts, low-value targets | Before institutional accounts |
| Tenant isolation | No multi-user orgs yet | First institution signs up |
| Penetration test | No budget | Before charging money |
| WAF | Nginx limits + app controls suffice at this scale | Sustained attack traffic |
| Field-level encryption at rest | Host provides volume encryption; manuscripts aren't retained | If you ever retain manuscripts |
| SOC 2 / ISO 27001 | Not applicable at this stage | Enterprise buyer asks |
| **Email verification** | No SMTP credentials are configured, so no email can be sent. `app_user.is_email_verified` exists and stays `0`; nothing is gated on it yet | When SMTP is available — it is the prerequisite for the quota increase §2 describes |
| **Password reset** | Same reason. **Consequence: a forgotten password means a lost account**, and the sign-in page says so plainly rather than leaving the user to discover it | Same trigger. The token machinery (single-use, 1 h expiry, invalidate all sessions) is specified in §2 and not yet built |
| **CAPTCHA after N failed logins** | Exponential delay is not implemented either; a fixed 15-minute window of 10 attempts per account and 30 per IP is in place instead. Never a permanent lockout, per §2 | If credential-stuffing traffic appears in the logs |
| **Login throttling survives a Redis outage** | The counters are Redis-backed and **degrade open**: with Redis down, logins keep working and brute-force protection is gone. Refusing all logins when a cache is unreachable turns a cache outage into a total outage, which is the worse failure at this scale | If the service is ever exposed to untrusted traffic at volume |
| **Anonymous report claiming** | A report submitted before signing in stays anonymous — it is not retroactively attached to the account. Attaching it would mean trusting a pre-login browser session to prove ownership | If users ask for it; needs a session-bound claim token with a short expiry |

### What IS built, for contrast

Not a gap list without the other side. As of the account work: bcrypt cost 12
with a SHA-256 pre-hash (bcrypt truncates at 72 bytes, and the policy
encourages long passphrases, so the truncation was reachable); server-side
sessions in `user_session` with 7-day idle and 30-day absolute expiry, both
enforced in the SQL `WHERE`; logout and password-change that delete rows
rather than clearing a cookie; enumeration resistance on register and login,
including a dummy bcrypt verification so a missing account takes as long as a
real one; app-wide CSRF that denies by default; ownership in the `WHERE`
clause on every report read, so one signed-in user cannot read another's
report even with its ULID; and `/account` export and delete as self-service
DPDP access and erasure.

Listing gaps deliberately is a strength, not an admission. An examiner or a prospective
institutional user asking "what about MFA?" gets a considered answer instead of a blank look.
