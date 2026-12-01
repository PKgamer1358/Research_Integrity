# Research Integrity Checker — Engineering Documentation Set

**Project:** Research Integrity Checker (RIC) — pre-submission reference verification platform
**Team:** Nishchith G A, Prajwal K, Pranav T M — RV College of Engineering, CSE
**Primary deliverable:** DBMS Laboratory semester project
**Secondary goal:** deployable SaaS product
**Doc set version:** 1.0 (2026-09-28)

---

## How to use this doc set

These documents are written to be read **in order** before any code is written, and then
used as the source of truth that you hand to a coding agent. The agent prompt in
`16-AI-AGENT-MASTER-PROMPT.md` references these files by name — the agent is expected to
read them, not to re-invent the decisions in them.

**Rule of engagement with the AI agent:** the agent writes code. It does not make product
decisions, it does not choose security trade-offs, and it does not get to skip the specs.
Every decision that costs money, exposes user data, or affects your grade is a human
decision recorded in these files first.

---

## Reading order

### Before you write a single line of code
| # | File | What it settles |
|---|------|-----------------|
| 01 | `01-PRE-BUILD-CHECKLIST.md` | Every decision, account, and artifact that must exist before coding starts |
| 02 | `02-HUMAN-ONLY-TASKS.md` | What an AI agent structurally cannot do for you, and who on the team owns each item |
| 03 | `03-DATA-SOURCES-LICENSING-BUDGET.md` | Which APIs, what they cost in credits, what licences allow, hard rate ceilings |

### The system design
| # | File | What it settles |
|---|------|-----------------|
| 04 | `04-ARCHITECTURE.md` | Components, request/job flow, module boundaries, job state machine |
| 05 | `05-DATABASE-DESIGN.md` | Full schema, normalisation, indexes, and every graded DBMS artefact |
| 06 | `06-VERIFICATION-PIPELINE.md` | The retraction waterfall, verdict states, pruned 3-level traversal, risk scoring |
| 07 | `07-API-CONTRACT.md` | Every endpoint, request/response shape, error code |

### The product
| # | File | What it settles |
|---|------|-----------------|
| 08 | `08-UI-UX-SPEC.md` | Pages, states, design system, motion policy, accessibility |
| 09 | `09-USER-WORKFLOW.md` | How a real user moves through the product, including failure paths |
| 10 | `10-FEATURES-SCOPE.md` | MVP vs v1 vs later, with explicit cut lines and rationale |

### Running it without getting owned or bankrupted
| # | File | What it settles |
|---|------|-----------------|
| 11 | `11-TRAFFIC-CONTROL.md` | Rate limits, queueing, backpressure, caching, upstream budget enforcement |
| 12 | `12-SECURITY.md` | Threat model, all controls, upload safety, DPDP obligations |
| 13 | `13-TESTING-QA.md` | Ground-truth dataset, fixtures, what "correct" means, load testing |
| 14 | `14-DEPLOYMENT-OPS.md` | Hosting choices with real 2026 free-tier numbers, migrations, backups, runbook |

### The things you didn't know to ask about
| # | File | What it settles |
|---|------|-----------------|
| 15 | `15-BEGINNER-GAPS.md` | 30+ items a first-time builder misses, each with why it bites and what to do |
| 16 | `16-AI-AGENT-MASTER-PROMPT.md` | The prompt to paste into your coding agent, phase by phase |

---

## Non-negotiables (read these five lines even if you read nothing else)

1. **Never show a green tick for "we could not verify this."** Three verdict states minimum:
   retracted / clean / unverifiable. Collapsing the third into the second is the single most
   damaging thing this product could do, and it is what your competitors do badly.
2. **Full 3-level citation expansion is not affordable on free API tiers.** Read the credit
   budget in `03` before you design the traversal. Depth 3 must be pruned and opt-in.
3. **Your grade lives in `05-DATABASE-DESIGN.md`.** Recursive CTE, stored procedures, triggers,
   views, transactions, GRANT/REVOKE. Ship those working before any SaaS polish.
4. **The upload endpoint is the most dangerous code in this project.** It accepts arbitrary
   files from the public internet. Human-review every line of it. See `12-SECURITY.md`.
5. **Retraction data goes stale.** A report generated against a 3-week-old snapshot is wrong
   and you will not find out. Data freshness is a feature, not an ops detail.

---

## Terminology used consistently across these docs

| Term | Meaning |
|------|---------|
| **Submission** | One user upload/paste of a manuscript or reference list |
| **Reference** | One bibliographic entry extracted from a submission |
| **Node** | Any paper in the citation graph, whether a direct reference or discovered during traversal |
| **Depth / hop** | Distance from the submission. Depth 1 = the user's own references. Depth 2 = references of those. Depth 3 = references of those. |
| **Verdict** | The integrity conclusion for one reference (see `06`) |
| **Report** | The full result of one submission, containing one ReportItem per reference |
| **Waterfall** | The ordered multi-source retraction check (OpenAlex → Crossref → local RW mirror) |
| **RW** | Retraction Watch |
| **Pruned expansion** | Expanding only suspicious nodes at depth 2→3 rather than all of them |
