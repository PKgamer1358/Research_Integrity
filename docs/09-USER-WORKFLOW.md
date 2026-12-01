# 09 — User Workflow

**Purpose:** how a real person moves through this product, including every path where it goes
wrong. Written as journeys rather than features, because features that don't sit inside a
journey don't get used.

---

## 1. Who actually uses this

| Persona | Situation | What they need in the first 30 seconds | What loses them |
|---------|-----------|---------------------------------------|-----------------|
| **Final-year UG / MTech student** (primary) | First paper, submitting to a journal in a week, anxious, no budget | Paste references, get a clear answer, no signup | Signup wall, jargon, a score with no explanation |
| **PhD scholar** | Thesis with 200+ references, wants a sweep before submission | Bulk handling, export they can work from | Reference limits that silently truncate, unexplained "unverified" |
| **Faculty guide / supervisor** | Vetting a student's draft before endorsing it | A PDF report they can annotate and send back | Anything that looks like a toy |
| **Research cell / plagiarism cell staff** (institutional buyer) | Screening theses for a department | Repeatable process, exports, defensible method | No methodology page; no audit trail |
| **Journal editor / reviewer** (secondary) | Screening a submitted manuscript's bibliography | Fast triage, confidence about what was checked | Overclaiming; false accusations of predation |

Design for the first persona. They are the majority, the least forgiving of friction, and the
ones your UGC-CARE differentiator actually serves.

---

## 2. Primary journey: anonymous first check

```
1. Arrives at "/" (from a search, a WhatsApp link from a labmate, or a faculty recommendation)
2. Reads one sentence. Understands what it is.
3. Sees the paste box immediately — no signup.
4. Pastes 41 references from their Word document.
   → Live counter: "Detected 41 references"  ← first moment of trust
5. Leaves depth at Standard (default). Clicks "Run check".
6. Processing page: named stages, real progress. ~45 s.
7. Report: score 34/100 Moderate. Problems first: 1 retracted, 3 venue flags, 4 unverified.
8. Expands the retracted one. Sees the reason, the date, the notice DOI, and which sources said what.
9. Fixes their manuscript.
10. Exports the annotated reference list to work from.
11. Only NOW is signup offered: "Save this report / get alerted if any of these is retracted later."
```

**Design rules this journey implies:**
- **Zero friction to first value.** No signup, no email, no tour.
- **Signup is offered after value is delivered**, framed as a benefit (save + alerts), never as
  a gate.
- Anonymous checks are session-scoped: the report URL works for that browser session and for
  7 days via an unguessable token, then expires. Say so on the report.
- **Anon limits:** 3 submissions/day, 50 references each, depth 1–2 only, no deep scan.

---

## 3. Journey: the thesis sweep (registered user)

```
1. Logs in. Dashboard: past reports, alert status.
2. Uploads thesis PDF (180 references, 6 MB).
3. Extraction finds 174 of 180 → 6 flagged for review with the raw text shown.
   → Honest reporting of what it missed, with the option to paste the 6 manually.
4. Chooses Deep scan (2 of 2 remaining today).
5. Processing takes ~4 min. They close the tab; the report URL is bookmarked.
6. Email arrives when complete.
7. Report: 2 retracted, 11 venue-flagged, 19 chain-risk, 14 unverified.
8. Works through the triage bar by category.
9. Exports PDF for the supervisor, CSV for their own tracking.
10. Enables "alert me if these are retracted later".
11. Six weeks later: email — "A paper in your thesis reference list was retracted on 12 Nov."
    → This is the moment that makes the product sticky. Nothing else you build matters as much.
```

---

## 4. Journey: supervisor review

```
1. Receives student's exported PDF.
2. Wants to verify independently → visits the site, uploads the same list.
3. Compares. Sees the methodology page, checks how "venue flag" is defined.
4. Trust decision happens here — on /how-it-works, not on the landing page.
```

**Implication:** `/how-it-works` is not filler. It is where your most influential users
(the ones who recommend you to a cohort) decide whether to believe you. It must explain the six
verdicts, the three sources, why depth 3 is pruned, and what the tool cannot do.

---

## 5. Failure journeys (build these deliberately)

### 5.1 Scanned PDF, no extractable text
```
Upload → extraction yields 0 references
→ "We couldn't find a reference list in this PDF. It may be a scanned image.
   Options: paste your references below · upload a text/BibTeX file · try the DOCX version"
→ Paste box pre-focused on the same page. No dead end, no back button needed.
```

### 5.2 Half the references are unverifiable
```
Report shows 14 of 41 unverified.
→ Banner: "14 references could not be verified. This is common for older papers, regional
   journals, and references without DOIs. It does not mean they are problematic."
→ Bulk action: "Add DOIs manually" → inline editor for those 14 → re-check just those
```
This path matters a lot for Indian-journal references specifically. If your tool feels broken
on exactly the literature your UGC-CARE feature targets, the differentiator is worthless.

### 5.3 Deep scan deferred by credit limit
```
Status DEFERRED
→ "We've reached today's limit on our data provider. Your deep scan is queued and will run
   after 00:00 UTC. We'll email you. Your standard-depth results are ready now."
```
Critically: **give them the depth-2 result immediately** rather than nothing. Partial value now
beats complete value maybe.

### 5.4 Sources disagree
```
Card shows both answers, the cautious verdict, and a link explaining why sync lag happens.
```

### 5.5 A clean report
```
"No retracted references found. 38 of 41 verified; 3 could not be checked."
→ Never say "your bibliography is clean" — say what you checked and what you couldn't.
```

---

## 6. The alert loop (the retention mechanism)

```
Daily RW ingest inserts a retraction
  → trg_after_insert_retraction flags affected reports needs_recompute = TRUE
  → scheduled job recomputes via sp_recompute_report_risk
  → for opted-in users: email
       "A paper you cited has been retracted
        Report: My thesis (checked 12 Sep)
        Paper: Kumar R et al., 'Efficacy of compound Z' (10.1234/…)
        Retracted: 12 Nov 2026 — data validity concerns
        [ View updated report ]"
  → report history preserved: old score and new score both visible with timestamps
```

Two design requirements:
- **Never overwrite report history.** A user must be able to see that the report changed and
  what changed. Silent mutation of a document someone based a decision on is a trust violation.
- **Alerts are opt-in**, with one-click unsubscribe. An unsolicited "your paper is compromised"
  email is alarming.

---

## 7. Onboarding (minimal by design)

No tour, no modal, no checklist. Instead:
- The landing page input **is** the onboarding.
- First report shows one inline tip on the first flagged card: "Click any reference to see how
  we checked it."
- After the first report, offer signup with a concrete benefit.

Registered-user first-run: dashboard with one sample report to explore and a single "Run your
first check" action. Nothing else.

---

## 8. What users are allowed to do with their data

| Action | Where | Notes |
|--------|-------|-------|
| See everything stored about them | `/account` | List submissions, reports, email, alert prefs |
| Export their data | `/account` → JSON download | DPDP access right |
| Delete one report | Report page | Immediate, cascades |
| Delete account + all data | `/account` | Confirmation step; immediate cascade; email confirmation after |
| Opt out of alerts | Email footer + `/account` | One click, no login required from the email link |
| Know how long things are kept | `/privacy` + on the submission form | Uploads 24 h, reports 12 months |

Build the delete path early. Retrofitting cascading deletion across MySQL + MongoDB + object
storage is genuinely painful, and DPDP expects it to work.

---

## 9. Journey metrics worth instrumenting

| Metric | Why |
|--------|-----|
| Landing → first submission started | Measures whether your one sentence works |
| Submission started → completed | Catches extraction failures |
| % references `UNVERIFIABLE` per submission | **Your single best quality metric.** If this climbs, matching is degrading |
| Report viewed → export or expand | Whether the report is actually useful |
| Anonymous → registered conversion | Whether the post-value signup framing works |
| Deep-scan requests vs quota | Tells you if the quota is wrong |
| Alert email → return visit | Whether the retention loop works |

Track these without tracking *content*. Counts and timings only — never log reference text or
manuscript content into analytics. See `12` §7.
