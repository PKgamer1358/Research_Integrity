# 01 — Pre-Build Checklist

**Purpose:** nothing in this file involves writing application code. All of it must be done
first, because each item either blocks the build or is expensive to change afterwards.

Work top to bottom. Do not start Phase 1 of the build until every **[BLOCKER]** is done.

---

## A. Decisions to lock (write the answer down, don't leave it implicit)

These are product/architecture decisions. An agent will silently pick one for you if you
don't, and it will pick wrong.

| # | Decision | Recommended answer | Why it matters |
|---|----------|--------------------|----------------|
| A1 | **[BLOCKER]** What is the default traversal depth? | Depth 2 default, depth 3 as explicit opt-in "Deep scan" | Depth 3 for everyone will exhaust your OpenAlex daily credits in ~12 submissions. See `03`. |
| A2 | **[BLOCKER]** Verdict states | 6 states, defined in `06` | Determines schema enum, UI colours, report copy. Changing later means a migration + UI rework. |
| A3 | **[BLOCKER]** Do you store the uploaded manuscript file after processing? | **No.** Extract references, store those, delete the file within 24h | Unpublished manuscripts are the highest-sensitivity data you will ever hold. Storing them creates a liability with no product benefit. |
| A4 | **[BLOCKER]** Anonymous use allowed? | Yes for depth-1 checks with a hard cap; account required for depth 2+ and saved reports | Determines auth design and rate-limit keying. |
| A5 | Risk score formula and weights | Depth-weighted, defined in `06` §5 | Examiners will ask "why these weights". Needs a defensible answer, not a magic number. |
| A6 | Reference extraction approach for v1 | PyMuPDF + regex + Crossref resolution. GROBID deferred to v2 | GROBID needs 3–4 GB RAM; affects hosting choice. See `14`. |
| A7 | Primary DB of record for retraction facts | Your own MySQL `retraction` table, seeded from the RW CSV mirror | Live API calls as the source of truth make your app slow and dependent on someone else's uptime. |
| A8 | Does the app ever *write* to an external service? | No. Read-only integrations only | Removes a whole class of risk and simplifies the security review. |
| A9 | Queue technology | Redis + RQ (not Celery) | RQ is ~1/5 the concepts for the same result at this scale. Fewer moving parts you don't understand. |
| A10 | Do you support non-DOI references? | Yes, but they resolve to `UNVERIFIABLE` unless a confident title match is found | Large share of Indian-journal and older conference papers have no DOI. Silently dropping them makes the tool useless for your target user. |
| A11 | Report retention period | 12 months, then auto-purge with prior notice | DPDP expects purpose-limited retention. See `12` §7. |
| A12 | Multi-user/institution support in v1? | No. Single-user accounts only | Multi-tenancy is a big design change; don't pay for it before someone asks. |

**Deliverable for section A:** a file `DECISIONS.md` in your repo with one line per row above
recording what you chose. The agent reads this. When you change your mind, change it there.

---

## B. Accounts and credentials to obtain

| # | Item | Cost | How | Owner |
|---|------|------|-----|-------|
| B1 | **[BLOCKER]** OpenAlex API key | Free | Required since 2026-02-13. Register at OpenAlex; without a key you get 100 credits/day and then HTTP 409 | |
| B2 | Contact email for Crossref polite pool | Free | Just an email address you put in every request as `mailto=`. No signup. Use a project address, not a personal one | |
| B3 | Semantic Scholar API key | Free | Request form. Without it you share one throttled pool with the world; with it you get a stable 1 req/s | |
| B4 | GitHub org/repo (private initially) | Free | | |
| B5 | Project email address | Free | `researchintegritychecker@…` or similar. Needed for B2, transactional email, and as the DPDP grievance contact | |
| B6 | Transactional email sender | Free tier | Brevo / Resend free tier for verification + notification mail. Do **not** use a personal Gmail SMTP | |
| B7 | Hosting account | Free tier | See `14` for the specific 2026 recommendation | |
| B8 | Domain name | ~₹500–900/yr | Optional for the course project, required for the SaaS. A `.app`/`.org` reads more credible than a free subdomain | |
| B9 | Error tracking | Free tier | Sentry free tier, 5k events/month | |

**Security note:** every one of these ends up as a secret in your environment. Read
`12-SECURITY.md` §5 before you put any of them anywhere. No key, password, or connection
string goes in the repo, in a code comment, in a screenshot for your report, or in a message
to the AI agent.

---

## C. Data to acquire and inspect *before* designing against it

This is the step beginners skip, and it is the highest-value step in this entire checklist.
You cannot design a schema for data you have not looked at.

| # | Task | Details |
|---|------|---------|
| C1 | **[BLOCKER]** Clone the Retraction Watch CSV mirror | `git clone https://gitlab.com/crossref/retraction-watch-data`. Updated on working days. |
| C2 | **[BLOCKER]** Actually open the CSV and count things | How many rows? How many have a usable `OriginalPaperDOI`? How many have an empty DOI? What are the distinct values of `RetractionNature`? What do the `Reason` codes look like — single value or multi-valued in one cell? **Write the answers down.** Your schema depends on them. |
| C3 | **[BLOCKER]** Pull 20 real works from OpenAlex and read the JSON | Look specifically at `is_retracted`, `referenced_works`, `ids.doi`, `primary_location.source`. Count how many `referenced_works` a typical paper in your field has — this number drives your entire traversal budget. |
| C4 | Pull the same 20 DOIs from Crossref | Compare. Note where they disagree with OpenAlex. Disagreement between sources is a product feature, not a bug — but you need to know how often it happens. |
| C5 | **[BLOCKER]** Download the UGC-CARE list | There is no API. It is published as a web list / downloadable file. Get it, look at the format, and write down how many journals, what identifiers are present (ISSN? name only?), and whether names are matchable to Crossref venue names. |
| C6 | Assess UGC-CARE matchability | This is a real risk: if the CARE list gives you journal *names* but no ISSN, matching it to Crossref venue records is a fuzzy-matching problem with a meaningful error rate. Find out now, not in week 8. |
| C7 | Collect 10 real PDFs to test extraction | Mix: a clean IEEE PDF, an Elsevier PDF, a scanned/OCR'd paper, an Indian-journal PDF, a paper with numbered references, a paper with author-year references, a thesis. Your extractor must survive all of these. |
| C8 | **[BLOCKER]** Build the ground-truth fixture set | See `13-TESTING-QA.md` §2. You need ~30 references whose true status you have verified *by hand*. Without this you cannot tell whether your pipeline works. |

---

## D. Repository and environment setup

| # | Task | Notes |
|---|------|-------|
| D1 | Initialise repo with `.gitignore` **first** | Python + env template. A `.env` committed in commit #1 lives in git history forever. |
| D2 | `.env.example` with every variable name, no values | This is what the agent reads to know what config exists. |
| D3 | `docker-compose.yml` for local MySQL + MongoDB + Redis | Removes "works on my machine". All three teammates get identical local infra. |
| D4 | Pin dependencies | `requirements.txt` with `==` versions, not `>=`. Unpinned deps mean the build breaks differently for each teammate. |
| D5 | Decide and document branch strategy | `main` protected; feature branches; one PR per phase. Even for 3 people this pays off when you're merging at 2 a.m. |
| D6 | Set up `pytest` skeleton with one trivial passing test | Getting the test harness in on day one is the difference between having tests and not. |
| D7 | Pre-commit hook for secret scanning | `detect-secrets` or `gitleaks`. Catches the credential you were about to commit. |
| D8 | Create `DECISIONS.md` (from section A) and `docs/` with this doc set | The agent needs them in-repo to read. |

---

## E. Course-specific preparation (do not skip — this is where the marks are)

| # | Task | Notes |
|---|------|-------|
| E1 | **[BLOCKER]** ER diagram, drawn and reviewed by all three of you | 14 entities per your synopsis. Draw it before writing DDL, not after. |
| E2 | **[BLOCKER]** Written FD list and UNF→1NF→2NF→3NF derivation | The examiner asks "prove it's in 3NF". A diagram is not a proof. Write the functional dependencies out explicitly per table. |
| E3 | SQL–NoSQL split justification, one page | Which data goes to MySQL, which to MongoDB, and *why each*. This is a graded objective in its own right. |
| E4 | List every graded DBMS artefact and who owns it | Recursive CTE, ≥2 stored procedures, ≥2 triggers, ≥1 view, transaction with rollback, GRANT/REVOKE roles, dynamic SQL. Assign each to a person. |
| E5 | Get the teacher's sign-off on the narrowed novelty claim | Your original claim ("no integrated platform exists") is refutable in one Google search. The defensible claim is "no platform combines UGC-CARE venue verification with recursive citation-chain risk scoring". Get that wording approved. |
| E6 | Add the commercial prior art to your literature survey | Manusights, Proofig RefGuard, SmartCiter, CiteDash, Zotero/EndNote's Retraction Watch integration. Acknowledging them and then narrowing your claim is *stronger* than pretending they don't exist, and it removes the examiner's best attack. |

---

## F. Definition of "ready to start coding"

You are ready when you can answer all of these out loud without looking anything up:

- [ ] What are the six verdict states and what colour is each?
- [ ] What is the average `referenced_works` count for a paper in our field, and therefore how many nodes does a depth-3 walk touch?
- [ ] How many OpenAlex credits does one submission cost at our default depth?
- [ ] Where does a retraction fact live — our DB or someone else's API?
- [ ] What happens to an uploaded PDF 24 hours after upload?
- [ ] Which teammate owns the recursive CTE?
- [ ] What is the exact `WITH RECURSIVE` query shape, at least on paper?
- [ ] Which 30 references form our ground-truth set, and what is each one's true status?

If any answer is "we'll figure it out while coding", that item is a future two-day
debugging session. Settle it now.
