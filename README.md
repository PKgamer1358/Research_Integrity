# Research Integrity Checker (RIC)

Pre-submission reference verification. Paste a manuscript or a reference list —
or upload a PDF — and it flags retracted citations, venue credibility problems,
and citation-chain risk, using a seven-state verdict model that never reports
CLEAN for something it could not verify.

- **Author:** Nishchith G A (RVCE, CSE) — DBMS Laboratory project, built solo
- **Docs:** the full specification is in [`docs/`](./docs); read
  `docs/00-INDEX.md` first, and `docs/DECISIONS.md` for every judgement call
  and why it went that way
- **Tests:** `pytest` — 1,545 passing, of which ~430 need MySQL running

---

## Setting up on a different machine

**Docker is not a shared server.** `docker-compose.yml` is in this repository,
so each machine runs its own MySQL, MongoDB and Redis locally. Nothing connects
to anybody else's laptop.

Three things are deliberately **not** in git, so a fresh clone is not yet a
working install:

| Missing | Why | How to get it |
|---------|-----|---------------|
| `.env` | holds live credentials | copy `.env.example` and fill it in (step 2) |
| `data/retraction-watch-data/` | 79 MB third-party corpus | clone it (step 6) |
| the populated database | lives in your Docker volume | migrate and ingest (steps 5–7) |

### 1. Clone

```powershell
git clone https://github.com/Nishu-23/research-integrity-checker.git
cd research-integrity-checker
```

This repository is **private**. To let someone else clone it, add them under
Settings → Collaborators on GitHub — do not send them a copy of your `.env`
to work around access.

### 2. Create your own `.env`

```powershell
Copy-Item .env.example .env
notepad .env
```

`.env.example` carries variable **names only**; every credential line is
empty. Fill in:

| Variable | What to put |
|----------|-------------|
| `MYSQL_PASSWORD`, `MYSQL_ROOT_PASSWORD`, `MYSQL_READER_PASSWORD` | passwords you choose — these create the containers, so pick them before step 4 |
| `SECRET_KEY` | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `OPENALEX_API_KEY` | **your own**, free from [openalex.org](https://openalex.org) — see the warning below |
| `CROSSREF_MAILTO` | your own email; it joins Crossref's polite pool and triples every rate limit |

> **Never share an API key or a `.env` file, not even with a teammate.**
> OpenAlex credits are billed against the key, so someone else's traffic eats
> your 100,000/day; and a key that leaks from either machine is attributable to
> whoever registered it. Both are free to obtain — register a second one.
>
> `.env*` is gitignored (with `!.env.example`), so a stray `.env.bak` cannot be
> committed by accident.

### 3. Python environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 4. Start the databases

```powershell
docker compose up -d
```

MySQL 8 on 3306, MongoDB on 27017, **Redis on 6380** — not the default 6379,
which avoids colliding with another Redis already running on the host.

### 5. Build the schema

```powershell
python scripts/migrate.py          # applies migrations/001 … 010 in order
python scripts/setup_db_users.py   # creates ric_web and ric_query
python scripts/setup_mongo.py      # collections and indexes
```

`migrate.py` is forward-only and records a checksum per file, so an applied
migration cannot be edited — add a new one instead.

`setup_db_users.py` is separate from migration 004 on purpose: migrations are
committed to git, so a password written into one would live in history forever.
The migration creates roles; the script creates the user and reads its password
from the environment.

### 6. Load the retraction corpus

```powershell
git clone https://gitlab.com/crossref/retraction-watch-data data/retraction-watch-data
python scripts/ingest_retraction_watch.py
python scripts/ingest_retraction_watch.py --backfill-authors
python scripts/ingest_retraction_watch.py --backfill-venues
```

About 72,800 notices, 190,000 authors and 8,750 venues. The two backfills exist
because the main ingest is idempotent on `rw_record_id`: with the corpus already
loaded, every row counts as "already present", so a later phase would never run.
Both are safe to re-run.

Without the authorship backfill, `author_overlap` is 0.0 for every candidate and
no reference without a DOI can clear the 0.820 match threshold — see
`docs/design/data-inspection.md` §10.7.

### 7. Optional, for a fuller demo

```powershell
python scripts/generate_synthetic_graph.py   # citation edges for chain risk
python scripts/seed_demo_graph.py            # the hand-verified 8-node graph
python scripts/refresh_venue_listings.py --limit 200   # DOAJ listings
```

### 8. Run it

```powershell
pytest                                                   # 1,545 tests
python -m flask --app app:create_app run --host 127.0.0.1 --port 5057 --debug
```

Then open <http://127.0.0.1:5057>. Use `127.0.0.1`, not `localhost`: on Windows
`localhost` resolves to IPv6 first and the dev server binds one address family,
which costs a failed connection attempt on every request.

To reach the admin panel, register an account at `/register`, then:

```powershell
python scripts/grant_admin.py your@email.example
```

### Working offline

```
DEMO_MODE=true
```

Runs the whole pipeline against the local corpus with no external calls and no
credit spend. References needing an upstream lookup come back as
*could not verify* rather than being guessed at.

---

## Working on this with someone else

Each person runs their own stack as above; only code moves between machines.

```powershell
git switch -c descriptive-branch-name
# edit, then
pytest
git add -A
git commit
git push -u origin descriptive-branch-name
```

Open a pull request rather than pushing to `main`, so the diff is reviewable.
Before committing, check `git status` — if `.env` or anything under `data/` ever
appears there, stop and fix `.gitignore` instead of committing it.

---

## Layering rules (`docs/04-ARCHITECTURE.md` §3)

- `app/web/` — Flask blueprints. **No SQL, no outbound HTTP.**
- `app/services/` — business logic. **No SQL strings, no HTTP calls.**
- `app/repositories/` — the only place SQL exists.
- `app/clients/` — the only place outbound HTTP exists.
- `app/security/` — authentication, password hashing, upload validation.

Violating any of these is a defect even if the code works.

## Non-negotiables (`docs/00-INDEX.md`)

1. Never render CLEAN for something we could not verify (seven-state verdict
   model; UNVERIFIABLE deliberately outranks CLEAN).
2. Default traversal depth is 2. Depth 3 is opt-in "Deep scan" only.
3. Retraction facts live in **our own** MySQL `retraction` table, seeded from
   Retraction Watch — never fetched live to answer a request.
4. The upload endpoint is the highest-risk code in the project
   (`docs/12-SECURITY.md` §4). Review every line by hand.
5. Retraction data goes stale; freshness is a first-class feature shown to the
   user, not an ops detail.
6. Uploaded manuscripts are never retained — deleted as soon as the references
   are extracted (`docs/DECISIONS.md` A3).
