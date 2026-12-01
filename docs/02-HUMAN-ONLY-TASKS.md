# 02 — Human-Only Tasks

**Purpose:** a coding agent can write most of this application. It structurally cannot do the
items below. If you hand the whole project to an agent and walk away, these are precisely the
things that will be missing, wrong, or silently fabricated — and several of them are the
things that decide your grade and your users' safety.

Each item is tagged with **why** an agent can't do it, because the reason matters more than
the list.

---

## 1. Things an agent cannot do because they require credentials or real-world identity

| Task | Why not the agent | Owner |
|------|-------------------|-------|
| Register the OpenAlex API key | Requires a real email, agreeing to terms as a legal person | |
| Obtain the Semantic Scholar key | Same | |
| Create hosting / database / Redis / Sentry accounts | Same | |
| Buy the domain, configure DNS | Payment + account ownership | |
| Set production environment variables on the host | Secrets must never pass through a model context or a chat log | |
| Configure the production DB root password and app-user grants | Same. Plus you must be the only one who knows them | |
| Set up the transactional email sender and verify the sending domain | Requires DNS records you control | |

**Hard rule:** never paste a real secret into a prompt, a code comment, or a commit. Give the
agent `.env.example` with variable *names* only. If a key has ever appeared in a chat, rotate it.

---

## 2. Things an agent cannot do because they require judgement you own

| Task | Why not the agent |
|------|-------------------|
| **Choosing the risk-score weights** | There is no correct answer derivable from code. It is a product decision you must be able to defend in a viva. An agent will invent plausible-looking numbers and you will not be able to justify them. |
| **Deciding what happens in ambiguous verdicts** | e.g. OpenAlex says retracted, Crossref says not. Which wins? Do you show both? This is a trust decision about your own product. |
| **Setting the fuzzy-match confidence threshold** | Where you draw the line between "matched" and "unverifiable" trades false positives against false negatives. Only you can decide which error is worse for your user. An agent will pick 0.85 because it looks reasonable. |
| **Deciding the depth-3 pruning heuristic** | Which depth-2 nodes are "suspicious enough" to expand is a domain judgement with a direct cost consequence. |
| **Scoping features in and out** | An agent asked to "make it good" adds features. Someone has to say no. |
| **Deciding whether to store manuscripts** | A privacy/liability trade-off, not a technical one. |
| **Writing the privacy policy and consent notice** | These are commitments made by you, as a legal person, to your users. An agent can draft; only you can commit. And you must actually do what they say. |

---

## 3. Things an agent cannot do because it has no access to ground truth

This is the most dangerous category, because the agent will produce confident output anyway.

| Task | Why not the agent |
|------|-------------------|
| **Building the ground-truth fixture set** | You must hand-verify ~30 references' true retraction status by going to the retraction notices yourself. An agent asked to "list 30 known retracted papers" will produce a mix of real and hallucinated DOIs. Every single fixture DOI must be human-verified against the actual Retraction Watch record or notice. |
| **Verifying the UGC-CARE list is current and correctly parsed** | The agent cannot open the UGC-CARE site reliably, and cannot tell whether the parse dropped 400 journals. You must spot-check counts and sample rows. |
| **Confirming extraction worked on your 10 test PDFs** | "It ran without error" is not "it extracted the references correctly". A human reads the output next to the PDF. |
| **Validating that the recursive CTE returns the right answer** | You need a hand-computed expected result for a small known citation graph. Otherwise you're trusting a query you can't check. |
| **Judging whether a risk score "feels right"** | Run 10 real papers through. If a well-known clean review paper scores 78/100 risk, something is wrong in a way no test will catch. |

**Concretely:** build a tiny citation graph by hand — 8 papers, known edges, 2 of them retracted
— insert it as a fixture, compute the expected depth-1/2/3 risk contribution on paper, and
assert the CTE returns exactly that. This single test is worth more than a hundred generated ones.

---

## 4. Things an agent should not do unsupervised because the blast radius is large

The agent may *write* these; a human must *review every line* before they run anywhere real.

| Area | What to review specifically |
|------|----------------------------|
| **The file upload endpoint** | Size limit enforced before read, not after. Extension AND content-type AND magic-byte check. Filename never used as a filesystem path. Files written outside any web-served directory. Explicit rejection of everything not on the allowlist. |
| **Any SQL built at runtime** (the NL-to-SQL module) | Every user-supplied value must be a bound parameter. Identifiers (table/column names) must come from a hard-coded allowlist, never from user input. This is the highest-risk code in the project after upload. |
| **Authentication and session handling** | Session cookie flags, password hash cost factor, whether password reset tokens are single-use and expiring. |
| **The DB grants** | Confirm the app user *cannot* `DROP`, and that the read-only role really is read-only. Test it by trying. |
| **Anything that deletes data** | Retention purge jobs. Run against a copy first. |
| **Dependency additions** | An agent will happily add a package with 3 GitHub stars. Check what it pulled in. |

---

## 5. Things that are human because they're social

| Task | Notes |
|------|-------|
| Getting the teacher's approval on the narrowed novelty claim | See `01` §E5 |
| Presenting and defending the recursive CTE in the viva | You have to understand it, not just possess it. If the agent wrote it and you can't explain it line by line, that's a failure mode with a direct mark penalty. |
| Dividing work across the three of you and keeping it divided | |
| Talking to 2–3 actual potential users (a research cell, a faculty guide, a PhD student) | The agent cannot tell you whether anyone wants this. |
| Deciding when to stop adding features | |

---

## 6. The "explain it back" gate

Before any agent-written component is considered done, the owning teammate must be able to
explain, without notes:

- What it does and why it exists
- What happens when its input is malformed
- What happens when the external API it depends on is down
- Where its output is stored and who can read it

If nobody on the team can do that for a given file, that file is a liability, not an asset.
This applies with particular force to the recursive CTE, the stored procedures, and the
dynamic-SQL builder — the three things most likely to be examined.

---

## 7. Suggested ownership split

Based on the phase plan in `04` and `16`:

| Person | Owns | Human-only items from this doc |
|--------|------|-------------------------------|
| **Nishchith** | Schema, ingestion pipeline, DB security/roles | §1 all credentials, §3 UGC-CARE validation, §4 DB grants review |
| **Prajwal** | Integrity engine: recursive CTE, triggers, procedures, transactions, scoring | §2 risk weights + pruning heuristic, §3 CTE correctness + hand-built graph fixture, §6 viva defence of the CTE |
| **Pranav** | Extraction/matching, dynamic SQL module, frontend, UI/UX | §2 confidence threshold, §3 PDF extraction validation, §4 upload endpoint + NL-to-SQL review |

Everyone reviews `12-SECURITY.md`. Security is not one person's job when three people can
each introduce a hole.
