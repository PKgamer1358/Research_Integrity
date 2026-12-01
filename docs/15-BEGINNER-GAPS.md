# 15 — Gaps a First-Time Builder Misses

**Purpose:** you asked what you've left out. This is that list — items that are not in your
synopsis, not obvious from tutorials, and each of which has bitten real projects. Ordered by how
badly it hurts when you discover it late.

---

## Part A — Correctness traps that make your output quietly wrong

### A1. DOI normalisation is the #1 source of cache misses and duplicate rows
`10.1234/ABC`, `10.1234/abc`, `https://doi.org/10.1234/abc`, `doi:10.1234/abc `, and
`10.1234/abc.` are the same paper. If you don't normalise to a single canonical form
(**lowercase, bare, trimmed**) at every entry point, you get duplicate `paper` rows, a cache hit
rate near zero, wasted credits, and a citation graph that doesn't connect.

**Fix:** one `normalise_doi()` function. Called at every boundary. Unit-tested for idempotency.
Enforced by a unique index on the normalised column.

### A2. `utf8` in MySQL is not UTF-8
MySQL's `utf8` charset is a 3-byte subset that cannot store many CJK characters or emoji. Author
names, transliterated titles, and pasted references will silently truncate or error.

**Fix:** `utf8mb4` / `utf8mb4_0900_ai_ci` on the database, every table, and the connection
string. Set it at creation — changing it later on a populated table is a painful migration.

### A3. Your pipeline assumes every reference is a journal article
Real bibliographies contain books, book chapters, theses, standards (IEEE/ISO), datasets,
software, websites, patents, and conference proceedings. None of those have retraction records
and most have no DOI. If they all fall into `UNVERIFIABLE`, a user with a humanities-heavy or
standards-heavy reference list sees a wall of grey and concludes your tool is broken.

**Fix:** detect reference *type* during parsing and add a seventh state, `NOT_APPLICABLE`:
"Books and standards aren't covered by retraction databases — we didn't check this one."
Different from "we tried and failed". Report those counts separately so the score isn't dragged
down by references that were never checkable.

### A4. Duplicate references within one submission
Users paste lists with the same paper twice, or with both the preprint and published version.
Counting it twice inflates the risk score.

**Fix:** dedupe by normalised DOI within a submission; show "cited twice" as a minor note (it's
mildly useful to the author anyway).

### A5. The retraction notice is not the retracted paper
A reference may cite the *notice* DOI rather than the original. Crossref `type` and the presence
of `update-to` distinguish them. Get this wrong and you'll report a retraction notice as "a
retracted paper", which looks incompetent to exactly the readers who notice.

### A6. Reinstatements exist
Already flagged in `03`/`05`, repeated here because almost nobody handles it: a retraction can be
reversed. If you only check "does a retraction row exist", you'll accuse a reinstated paper.

### A7. Timezones
Store everything in UTC. Display in the viewer's local timezone. Your "daily" quota reset, your
ingest schedule, and your report timestamps must all agree about what day it is. Mixed local/UTC
handling produces quota bugs that only appear for users in some timezones.

### A8. Non-English and transliterated references
Author names with diacritics, Devanagari titles, Chinese author names in Pinyin vs characters.
Your fuzzy matcher must fold Unicode to a comparable form and lower the author-name weight
rather than rejecting the match.

---

## Part B — Things that make your results unexplainable

### B1. You have no method version, so you can't explain why two reports differ
A user checks the same paper in October and December and gets different scores. Was it new
retraction data, a changed threshold, or a bug? Without a recorded method version, you cannot
answer — and you will be asked, in a viva and by users.

**Fix:** `method_version` column on `integrity_report`, incremented whenever thresholds, weights,
or the pruning rule change. A `CHANGELOG-METHOD.md` describing each version. Show it in the
report footer. This is cheap and makes you look substantially more serious.

### B2. You don't record *why* a verdict was reached
Storing only the final verdict means you can never debug a complaint. Store the per-source
answers, the match method, the confidence, and the depth counts in `details_json` (`05` §4).
Storage is free; the ability to answer "why did you flag my paper" is not.

### B3. No measurement, so no idea if you're improving
Without the ground-truth suite run on a schedule (`13` §10), a refactor that drops recall from
0.90 to 0.70 is invisible. Track precision/recall/unverifiable-rate in a committed file so
changes show up in diffs.

---

## Part C — Ethical and legal exposure you haven't considered

### C1. Retraction ≠ misconduct, and your UI must not imply otherwise
Papers are retracted for honest error, journal error, author self-request, publisher mergers, and
misconduct. Labelling all of them with a red "RETRACTED — do not cite" badge and a reason string
lifted verbatim from a database can defame authors who did nothing wrong.

**Fix:** always attribute the reason to its source ("Retraction Watch records the reason as:
…"), never editorialise, and include one line explaining that retraction has many causes
including honest error.

### C2. Calling a journal "predatory" is an accusation
You are matching a journal name against a list, possibly fuzzily. If you display "Predatory
journal" and you're wrong — or the publisher disagrees — that's a defamation exposure with a
motivated complainant.

**Fix:** state only verifiable facts. "Not listed in UGC-CARE" and "Not indexed in DOAJ" are
facts about lists. "Predatory" is a judgement. Use the facts. Also never publish aggregate public
"worst journals" rankings (`10`, cut list).

### C3. You are implying UGC endorsement by using the UGC-CARE name
Using a government body's list and name in a commercial product can read as affiliation.

**Fix:** an explicit disclaimer on `/data-sources` and in the report footer: "UGC-CARE list data
is used for reference. This service is not affiliated with, endorsed by, or operated by the
University Grants Commission." One sentence, removes the ambiguity.

### C4. No correction path for people you flag
If an author believes you've wrongly flagged their paper, there must be a way to tell you. This
matters ethically, and it's also your early-warning system for systematic matching bugs.

**Fix:** a "report an error with this result" link on every card, routing to your project email
with the item ID prefilled.

### C5. Your product name may collide with an existing one
"Research Integrity Checker" is one word away from Manusights' "Reference Integrity Checker",
which is a live product. Fine for a course project; a real problem if you commercialise —
trademark collision and search-result confusion both.

**Fix:** do a name search before the SaaS launch. Pick something distinctive.

### C6. AI-generated code and academic integrity
You are planning to build a graded project largely with a coding agent. Many institutions now
require disclosure of AI assistance, and the rules vary by department.

**Fix:** ask your faculty guide *explicitly* what disclosure is required, before you build — not
after. Keep a record of what was AI-assisted. And note the practical side: `02` §6's
explain-it-back gate exists partly because an examiner asking you to explain your own recursive
CTE is the most likely way this becomes a problem.

---

## Part D — Operational gaps

### D1. Your demo depends on the internet, and college networks are hostile
Live API calls during a viva, on a filtered campus network, with three teammates testing
simultaneously, is a genuinely likely failure.

**Fix:** build a **demo mode** — a seeded database with ~500 papers, a known citation graph, and
known retractions, where every code path works with zero network calls. Have it ready and
rehearsed. This is possibly the highest-value item in this entire document for your grade.

### D2. No staging environment
You will test in production at some point, and it will be the time you break something.

**Fix:** even just a second Docker Compose stack on different ports, with seeded data. It doesn't
need to be hosted.

### D3. Email deliverability
Verification and alert emails will land in spam without SPF, DKIM, and DMARC records on your
sending domain. You'll conclude your signup flow is broken when it's actually working.

**Fix:** use a transactional provider and complete their domain verification. Test delivery to
Gmail and to a university address (university filters are stricter).

### D4. Idempotent emails
A retry loop that resends "your paper was retracted" five times is alarming and unprofessional.

**Fix:** record `(user, report, paper, alert_type)` as sent before dispatching; check before send.

### D5. Analytics and cookie consent
Dropping Google Analytics on a site serving Indian users, without consent, conflicts with the
DPDP posture you're claiming in your privacy notice.

**Fix:** either no third-party analytics (use your own counters — you already have Redis), or a
genuine consent banner. Self-hosted counters are simpler and better aligned with the trust
positioning.

### D6. Bus factor of one on credentials
If one teammate holds every credential and is unreachable during demo week, you're stuck.

**Fix:** a shared password manager (Bitwarden free) with the team, and a written note of which
accounts exist. Not a text file in the repo.

### D7. Screenshots with real data
Report screenshots for your documentation may contain real DOIs, real user emails, and your API
key in a URL bar.

**Fix:** use demo-mode data for every screenshot. Check the browser URL bar and any visible
terminal before capturing.

### D8. Writing the report at the end
Your normalisation derivation, EXPLAIN outputs, and design rationale are far easier to write
while you're doing the work than three weeks later from memory.

**Fix:** a `docs/report-notes.md` updated at the end of each wave. `EXPLAIN` outputs and
before/after timings pasted in as you get them.

### D9. No code licence decision
If this becomes a SaaS, your repo's licence (or absence of one) matters. No licence means nobody
else may legally use it — which may be exactly what you want, but decide deliberately.

---

## Part E — Product gaps

### E1. The score can go down for reasons that look like bugs
A report re-checked after you retune weights produces a different number, and users will assume
error. Combined with B1: show method version and a short "what changed" note when a report is
recomputed.

### E2. No "what this tool cannot do" statement
Every serious verification tool has one; its absence reads as overclaiming. Put it on
`/how-it-works`: we do not detect plagiarism, we do not assess whether a citation supports your
claim, we do not cover books or standards, our coverage of regional journals without DOIs is
limited, and a clean result is not an endorsement.

Counter-intuitively, stating limits increases trust with this audience.

### E3. Nothing for the user who just wants one DOI checked
Some users arrive wanting to check a single paper, not a bibliography. A single-DOI quick-check
box is trivial to add on top of the same pipeline and is a natural entry point (and a good
shareable link).

### E4. The user's own paper may be in the reference list
Self-citations are normal. No special handling needed, but don't let a self-cited retracted
paper produce confusing copy.

### E5. No feedback loop from the review queue into matching quality
Your admin review queue (`07` §6) generates exactly the labelled data that would let you tune
your threshold. Log every confirm/reject with the confidence score that produced it. After a few
hundred decisions you can pick a threshold from evidence rather than intuition — and that's a
genuinely good line in your report.

---

## Part F — The five that will actually bite you first

If you only act on five items from this document:

1. **A1 — DOI normalisation.** Silent, pervasive, poisons everything downstream.
2. **D1 — Offline demo mode.** Highest grade risk in the whole project.
3. **A3 — Non-article references.** Makes the tool look broken for real bibliographies.
4. **C1/C2 — Accusation framing.** Report facts about lists, never judgements about people.
5. **B1 — Method versioning.** Cheap now; unanswerable questions later without it.
