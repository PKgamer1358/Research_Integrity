# 08 — UI/UX Specification

**Design thesis for this product:** you are building a *trust instrument*, not a consumer app.
Researchers and institutional staff decide whether to believe a tool in the first five seconds,
and what earns belief is legibility, specificity, and visible honesty about uncertainty — not
polish. Every design decision below follows from that.

The corollary, which is worth stating plainly: **heavy animation and marketing gloss actively
hurt you here.** None of your competitors use it. A researcher landing on a motion-heavy page
for a research-integrity tool reads "marketing-first, unclear if it works". Motion has exactly
one legitimate job in this product — explaining the pipeline — and §7 scopes it to that.

---

## 1. Page inventory

| Route | Page | Job it does |
|-------|------|-------------|
| `/` | Landing | Explain what this is in one screen; get the first check started |
| `/check` | Submission | Upload or paste; choose depth |
| `/check/{id}` | Processing | Honest progress, not a spinner |
| `/report/{id}` | Report | The product |
| `/report/{id}/chain/{n}` | Chain detail | Why a reference was flagged |
| `/how-it-works` | Methodology | **Trust asset.** Explains six verdicts, three sources, depth limits |
| `/data-sources` | Attribution | Sources, licences, freshness timestamps |
| `/query` | NL query console | The dynamic-SQL feature |
| `/reports` | History | Past reports, re-check status |
| `/account` | Account | Settings, data export, delete account |
| `/admin/*` | Admin | Review queue, health, ingest controls |

---

## 2. Design system

### Colour — semantic, and carrying the verdict model

```
Verdict colours (must be distinguishable for colour-blind users — never colour alone)
  RETRACTED      #B42318   red      + ✕ icon    + bold label
  CONCERN        #B54708   orange   + ! icon    + label
  VENUE_FLAG     #A15C07   amber    + ⚑ icon    + label
  CHAIN_RISK     #6941C6   purple   + ⛓ icon    + label
  CLEAN          #027A48   green    + ✓ icon    + label
  UNVERIFIABLE   #475467   grey     + ? icon    + label

Neutrals
  text primary   #101828      surface        #FFFFFF
  text secondary #475467      surface alt    #F9FAFB
  border         #EAECF0      surface sunken #F2F4F7

Brand accent     #175CD3   (deep blue — institutional, not startup-purple)
```

**Rule: never signal a verdict with colour alone.** Every verdict chip carries icon + text +
colour. ~8% of men have some colour-vision deficiency; a red/green-only design fails them at
exactly the moment the information matters most.

### Typography
```
Headings   Inter / system-ui, 600
Body       Inter / system-ui, 400, 16px, line-height 1.6
Mono       ui-monospace — DOIs, generated SQL, reference strings
```
Reference strings and DOIs go in mono. They're identifiers; users scan them character by
character.

### Spacing & layout
8px base scale (8/16/24/32/48/64). Max content width 1200px; report text column 720px.
Mobile-first: 16px side gutters, no horizontal scroll at 360px.

### Dark mode
Support it. Researchers work at night. Define tokens on `:root`, override under
`prefers-color-scheme: dark`, and re-verify verdict-colour contrast in both themes — the amber
and orange are the ones that fail first.

---

## 3. The landing page

**Above the fold, in order:**
1. **One sentence of what it does.** "Check your reference list for retracted papers, predatory
   venues, and citation-chain risk — before you submit."
2. **The input, immediately.** Paste box + upload button *on the landing page*. Don't make
   people click through to try it. Anonymous depth-1 checks with a 3/day cap.
3. **A trust line with real numbers**, pulled live from your DB: "Checking against 63,412
   retraction records, updated 4 hours ago." Live numbers beat adjectives.
4. **The pipeline diagram** (see §7 — this is where motion is allowed).

**Below the fold:**
5. A real sample report — anonymised, actual output, not a mockup.
6. The six verdicts explained in one compact row. This is your differentiator; state it:
   "We show 'could not verify' as its own result. We never show a green tick for a paper we
   couldn't check."
7. Data sources with logos/names and licences.
8. Footer: attribution, privacy, terms, contact.

**What does not go on the landing page:** testimonials you don't have, institution logos you
don't have permission to use, invented statistics, a countdown timer, an "AI-powered" badge.
Every one of those reduces trust with this audience, and fabricated endorsements aren't
something you should build regardless.

---

## 4. The submission page

```
┌────────────────────────────────────────────────────────────┐
│  Check your references                                     │
│                                                            │
│  ┌──────────────────────────────────────────────────────┐  │
│  │  Drop a PDF here, or paste your references below      │  │
│  │                   [ Choose file ]                     │  │
│  └──────────────────────────────────────────────────────┘  │
│  ┌──────────────────────────────────────────────────────┐  │
│  │  Paste references (one per line), BibTeX, or RIS…    │  │
│  │                                                      │  │
│  └──────────────────────────────────────────────────────┘  │
│  Detected: 41 references                    ← live count   │
│                                                            │
│  Scan depth                                                │
│   ◉ Standard (2 levels)   ~45 s    Recommended             │
│   ○ Deep (3 levels)       ~4 min   2 of 2 remaining today  │
│      ⓘ Deep scans expand only suspicious branches — see    │
│        how we choose  →                                    │
│                                                            │
│  ☐ Email me if any of these papers is retracted later      │
│                                                            │
│  Your file is deleted after processing. We keep the         │
│  extracted reference list, not your manuscript.  Privacy → │
│                                                            │
│                                        [ Run check → ]     │
└────────────────────────────────────────────────────────────┘
```

**Details that matter:**
- **Live reference count as they paste.** Immediate feedback that the parser understood them.
- **Honest time estimates**, derived from your measured p50, not optimistic guesses.
- **Quota shown before they choose**, not after they hit the limit.
- **The privacy line is on the form**, where the decision is made — not buried in a policy page.
- The deep-scan explainer link matters: users will ask why "3 levels" doesn't mean everything.
  Tell them, on the page, in one sentence, with a link to the reasoning.

---

## 5. The processing page

Never show a bare spinner. You know the stages; show them.

```
Checking 41 references                                    62%
████████████████████████████░░░░░░░░░░░░░░░

✓ Extracted 41 references
✓ Matched 37 to known papers · 4 need manual review
✓ Checked retraction status against 3 sources
◐ Expanding citation chains… 1,240 of ~1,800 papers
○ Calculating risk scores

Leave this page if you like — we'll keep working.
Your report: /report/01J8XR5B2C8D1F
```

- Give the report URL **before** it's ready so users can bookmark and come back.
- If `DEFERRED`: say exactly what happened. "We've hit today's data-source limit. Your check is
  queued and will finish after 00:00 UTC — we'll email you." Users forgive honest limits; they
  don't forgive silent stalls.
- If `PARTIAL`: say so here and on the report.

---

## 6. The report page — the product

### 6.1 Header
```
┌──────────────────────────────────────────────────────────────┐
│  Integrity Report                    Generated 28 Sep, 10:15 │
│                                                              │
│      ┌─────────┐   Moderate risk                             │
│      │  34.2   │   1 retracted · 3 venue concerns            │
│      │  /100   │   4 could not be verified · 33 clean        │
│      └─────────┘   [ How is this calculated? ]               │
│                                                              │
│  Retraction data current as of 28 Sep 2026, 04:00 UTC        │
│  Scan depth: 2 levels                                        │
│                                        [Export ▾] [Re-check] │
└──────────────────────────────────────────────────────────────┘
```

The score is always accompanied by its breakdown and a link to the method. A naked number
invites distrust; a number with its components invites scrutiny, which is what you want.

### 6.2 Triage bar
```
[ All 41 ]  [ 🔴 Retracted 1 ]  [ 🟡 Venue 3 ]  [ ⚫ Chain 6 ]  [ ⚪ Unverified 4 ]  [ 🟢 Clean 33 ]
```
Default view: **problems first**, clean collapsed. Nobody opens this tool to read 33 green rows.

### 6.3 Reference card (the atomic unit)
```
┌──────────────────────────────────────────────────────────────┐
│ 🔴 RETRACTED                                    Reference 12 │
│                                                              │
│ Kumar R, et al. "Efficacy of compound Z in murine models."   │
│ Journal of Applied Biology, 2019.                            │
│ 10.1234/jab.2019.1122                          [copy]        │
│                                                              │
│ Retracted 11 Apr 2023 · Reason: concerns about data validity │
│ Retraction notice: 10.1234/jab.2023.0455            [open ↗] │
│                                                              │
│ Sources: Retraction Watch ✓ retracted · OpenAlex ✓ retracted │
│          Crossref — no notice recorded                       │
│          ⓘ Sources disagree. We report the most cautious     │
│            result. Why? →                                    │
│                                                              │
│ Matched by DOI (exact)                                       │
│                                          [ View chain → ]    │
└──────────────────────────────────────────────────────────────┘
```

The per-source row is your credibility. It shows the user *how* you know, lets them check you,
and turns source disagreement from an embarrassment into a feature.

### 6.4 The `UNVERIFIABLE` card — design this one most carefully
```
┌──────────────────────────────────────────────────────────────┐
│ ⚪ COULD NOT VERIFY                             Reference 28 │
│                                                              │
│ Sharma P. "Regional study of groundwater quality."           │
│ Indian Journal of Environmental Studies, 2016.               │
│                                                              │
│ We could not find this paper in Crossref, OpenAlex, or       │
│ Semantic Scholar. No DOI was present in the reference.       │
│                                                              │
│ This does NOT mean the paper is retracted or invalid — it    │
│ means we could not check it. Please verify manually.         │
│                                                              │
│ What we tried: DOI extraction · Crossref title search ·      │
│                Semantic Scholar title search                 │
│                                    [ Search manually ↗ ]     │
└──────────────────────────────────────────────────────────────┘
```

Two things here are non-negotiable: the explicit "this does not mean it's bad" sentence, and
the list of what you tried. Without the first, you're implying an accusation you can't support.
Without the second, the user can't tell whether to trust the gap.

### 6.5 Chain-risk card
```
┌──────────────────────────────────────────────────────────────┐
│ ⚫ CITES RETRACTED WORK                          Reference 7 │
│                                                              │
│ Smith J, Doe A. "Novel biomarker for X."                     │
│ J Predatory Sci, 2019 · 10.1234/jps.2019.0042                │
│                                                              │
│ This paper is not retracted. But of the 38 papers it cites,  │
│ 3 have been retracted — and 2 more are retracted one level   │
│ deeper.                                                      │
│                                                              │
│ Depth 1: ███ 3 of 38 retracted                               │
│ Depth 2: ░░ 0 of 412                                         │
│ Depth 3: ██ 2 of 1,180                                       │
│                                                              │
│ Also: venue not listed in UGC-CARE or DOAJ  🟡               │
│                          [ Show citation chain → ]           │
└──────────────────────────────────────────────────────────────┘
```

### 6.6 Chain visualisation
A simple force or layered graph: the reference at the centre, depth rings outward, retracted
nodes in red, everything else muted. Cap at 200 nodes; beyond that show a table instead and say
why. **Static SVG is fine** — this needs to be readable and exportable, not interactive
eye-candy. If you build one motion element here, make it the progressive reveal of depth rings,
because that actually teaches the concept.

### 6.7 Export
- **PDF** — the one users actually use (emailing a supervisor). Must include: score, breakdown,
  every flagged reference with reasons, data-freshness timestamps, source attribution, and a
  "generated by, method version" footer.
- **CSV** — one row per reference, all verdict columns.
- **Annotated reference list** — their original list with inline flags, ready to paste back into
  a manuscript for revision. This is the highest-value export and almost nobody offers it.

---

## 7. Motion policy (scoped deliberately)

**Allowed, because it explains something:**
1. **One pipeline animation on the landing page.** Four stages lighting in sequence:
   references → matched → checked against 3 sources → chain expanded. 3–4 seconds, loops once,
   then rests. This genuinely teaches what the product does.
2. **Progressive depth reveal in the chain visualisation** — depth rings appearing in order.
3. **Micro-interactions under 200 ms**: chip hover, card expand, button press.
4. **Skeleton loaders** while report sections stream in.

**Not allowed:**
- Full-page or hero background animation
- Parallax scroll effects
- Auto-playing video
- 3D scenes
- Anything that delays first paint or the input box being usable
- Motion on the report page itself — people are reading and making decisions there

**Implementation (cheapest to most):**

| Approach | Cost | Use for |
|----------|------|---------|
| **CSS/SVG animation, hand-written** | Free, no dependency | The pipeline diagram, micro-interactions. **Recommended.** |
| **Lottie** (`lottie-web` + a JSON file) | Free | If you want a more illustrative pipeline animation than you can hand-code |
| **Rive** | Free tier | Only if you need scroll/hover-driven interactivity. Probably overkill |
| Spline / 3D | Free tier | Skip. Heavy, slow on mobile, wrong register for this audience |

**How "connecting" a motion tool works** (since it's a common misconception): you don't
integrate with an API. You author on their editor, export a file (`.json` for Lottie, `.riv` for
Rive), drop it in `/static/`, load their runtime `<script>`, and point it at the file. No key,
no webhook, no server involvement. It's an asset, like an image.

**Hard requirement:** respect `prefers-reduced-motion`. If the user's OS says they don't want
motion, render the static final frame. This is an accessibility requirement, not a preference.

---

## 8. Accessibility (non-negotiables)

| Requirement | Why it's not optional here |
|-------------|---------------------------|
| WCAG AA contrast (4.5:1 body, 3:1 large) | Check every verdict colour in both themes |
| Never colour alone | Icon + text on every verdict |
| Full keyboard navigation | Tab order, visible focus rings — never `outline: none` |
| Semantic HTML | Real `<button>`, `<table>`, `<nav>`; `<div onclick>` is not a button |
| ARIA live region for progress | Screen readers must hear stage changes |
| Alt text on the chain graph | Plus the table fallback, which doubles as your no-JS path |
| Labels on every input | Placeholder text is not a label |
| `prefers-reduced-motion` | §7 |
| Works without JS for core reading | The report must be readable server-rendered; JS enhances |

Institutional buyers in particular ask about accessibility. Getting it right costs little at
this scale and is expensive to retrofit.

---

## 9. Copy guidelines

| Do | Don't |
|----|-------|
| "3 of 38 cited papers have been retracted" | "High citation risk detected" |
| "We could not verify this reference" | "Not found" (ambiguous — reads as a verdict) |
| "Retraction data current as of 28 Sep, 04:00 UTC" | "Up to date" |
| "Sources disagree; we report the most cautious result" | Hiding the disagreement |
| "This venue is not listed in UGC-CARE" | "Predatory journal" (an accusation you may not be able to support) |
| "Deep scan expands suspicious branches only" | "Checks everything 3 levels deep" (untrue) |

**Never state or imply misconduct.** Say what the data says: retracted, not listed, could not
verify. The inference is the reader's to make. This isn't only ethics — it's also the difference
between a defensible product and one that generates complaints from journals and authors.

---

## 10. Empty, error, and edge states (build all of them — they are most of your UX)

| State | Design |
|-------|--------|
| No submissions yet | Sample report to explore + one-line "paste anything to start" |
| Extraction found 0 references | Explain likely causes (scanned PDF, unusual format) + paste fallback + accept a plain list |
| All references clean | Celebrate briefly, but still show the data-freshness line and what was checked |
| Report is `PARTIAL` | Persistent banner: what was and wasn't covered, and why |
| `DEFERRED` | Honest limit explanation + ETA + email option |
| Quota exhausted | Show reset time; offer account signup if anonymous |
| Upload rejected | Say which rule failed (size/type), not "invalid file" |
| Malware detected | Neutral message, no internals. Log and alert |
| Upstream down | Degraded-mode banner: "Venue checks unavailable right now; retraction checks unaffected" |
| Stale data | Amber banner with exact age |
| Mobile | Cards stack; chain graph → table; export still works |
