"""Resolves a reference string to a paper, with a confidence score.

Stage 2 of the pipeline (docs/04 §4.2), implementing the cascade in docs/06
§3.1 and the confidence formula in §3.2:

    confidence = 0.55 x title_similarity
               + 0.25 x author_overlap
               + 0.20 x year_proximity

    A DOI exact match bypasses this entirely -> 1.00

Threshold 0.82 (DECISIONS.md M1). Below it the reference resolves to
UNVERIFIABLE and is flagged for review — NEVER to CLEAN.

THE CASCADE IS LOCAL-FIRST, which is not only an optimisation. docs/03 §4.2
rule 3 requires checking our own database before any API, and that same
ordering is what lets the whole pipeline run with no network at all in
DEMO_MODE: a reference whose DOI is already in `paper` is resolved exactly, for
zero credits, offline.

WHY THE THRESHOLD BIASES TOWARD UNVERIFIABLE, which is the judgement
docs/02 §2 says the team must own: the two errors are not symmetric. A false
match attributes a retraction to a paper the author never cited — an accusation
we cannot support. A false unverifiable tells the author to check something
manually. The first is unrecoverable, the second is an inconvenience, so the
line sits where it produces more of the second.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from app.integrity.scoring import MATCH_CONFIDENCE_THRESHOLD
from app.matching.doi import first_doi, normalise_doi

logger = logging.getLogger(__name__)

# docs/06 §3.2 weights.
WEIGHT_TITLE = 0.55
WEIGHT_AUTHORS = 0.25
WEIGHT_YEAR = 0.20

DOI_EXACT_CONFIDENCE = 1.00


class MatchMethod:
    """Mirrors the submission_reference.match_method ENUM."""

    DOI_EXACT = "doi_exact"
    CROSSREF_BIBLIO = "crossref_biblio"
    S2_TITLE = "s2_title"
    FUZZY_TITLE = "fuzzy_title"
    NONE = "none"


@dataclass(frozen=True)
class MatchResult:
    paper_id: int | None
    confidence: float | None
    method: str
    candidate_title: str | None = None
    candidate_doi: str | None = None
    score_parts: dict[str, float] = field(default_factory=dict)

    @property
    def is_confident(self) -> bool:
        """Whether this match is strong enough to assert anything about."""
        return (self.paper_id is not None
                and self.confidence is not None
                and self.confidence >= MATCH_CONFIDENCE_THRESHOLD)

    @property
    def needs_review(self) -> bool:
        """Matched something, but too weakly to use — the review queue case."""
        return self.paper_id is not None and not self.is_confident

    @classmethod
    def unmatched(cls) -> MatchResult:
        return cls(paper_id=None, confidence=None, method=MatchMethod.NONE)


# ---------------------------------------------------------------------------
# Feature extraction from a raw reference string
# ---------------------------------------------------------------------------

_YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")

# A surname-shaped token: initial capital then at least one more letter. Also
# accepts internal hyphens and apostrophes (Smith-Jones, O'Brien).
#
# TWO letters is the floor, not three. Wu, Li, Xu, Ma, Ye, Yu and Oh are all
# common surnames, and a three-letter floor silently discards every one of
# them — which would make exactly the references with East Asian authorship
# the hardest to verify. The cost of the looser pattern is more non-name
# tokens, which _NOT_SURNAMES absorbs.
_SURNAME_RE = re.compile(r"\b([A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)*)\b")

# Words that look like surnames but are not. Without this list, "Journal",
# "Proceedings" and publisher names dominate the author set and the overlap
# term becomes noise.
_NOT_SURNAMES = frozenset({
    "Journal", "Proceedings", "Conference", "International", "Review",
    "Letters", "Reports", "Research", "Science", "Nature", "Advances",
    "Transactions", "Annals", "Bulletin", "Archives", "Frontiers", "Press",
    "Springer", "Elsevier", "Wiley", "Routledge", "Taylor", "Francis",
    "Academic", "University", "Available", "Accessed", "Retrieved",
    "Abstract", "Article", "Paper", "Vol", "Volume", "Issue", "Suppl",
    "January", "February", "March", "April", "June", "July", "August",
    "September", "October", "November", "December",
    # Short tokens the two-letter pattern now reaches: editorial apparatus and
    # structural words, never names.
    "In", "Ed", "Eds", "Et", "Al", "No", "Pp", "On", "Of", "The", "And",
    "At", "By", "For", "From", "An", "As", "Is", "It", "To", "With",
    "Part", "Ser", "Series", "Ch", "Chap", "Sec", "Fig", "Tab",
    "Doi", "Isbn", "Issn", "Http", "Https", "Www",
})

# Where the author list stops.
#
# A fixed character window cannot find this. "Wang Z, Wu Q." ends at character
# 13, and scanning 140 characters past it pulls the title and venue in as
# authors, which inflates the Jaccard denominator until the author term
# contributes nothing at all. That alone held the fuzzy path below its own
# threshold, making the whole cascade step decorative.
_PAREN_YEAR_RE = re.compile(r"\(\s*(?:19|20)\d{2}")
# IEEE and ACM wrap the title in quotes, so the opening quote is a harder
# boundary than any initial: it marks where the author list provably ended.
_QUOTE_START_RE = re.compile("[\"“«]")
# A one- or two-letter capitalised token followed by a period: the trailing
# initial of the last author, in Vancouver, IEEE and APA styles alike.
_INITIAL_END_RE = re.compile(r"\b[A-Z]{1,2}\.(?=\s|$|[,;)])")
# A surname immediately after an initial — "Z. Wang". Styles that lead with
# initials put the surname AFTER the period, so a cut at the period alone
# discards the very name being looked for.
_TRAILING_SURNAME_RE = re.compile(r"\s*(?:,|&|and|\.)*\s*[A-Z][a-z'-]+")
# Whether the reference leads with an initial ("Z. Wang") rather than a
# surname ("Wang Z"). The two styles put the surname on opposite sides of the
# period, so only the first wants the trailing reach — applied to the second
# it would swallow the opening word of the title.
_LEADS_WITH_INITIAL_RE = re.compile(r"^\s*[A-Z]\.")

# How far past one initial boundary another may sit and still belong to the
# same author list. ", & Wu, Q." is ten characters; a title runs longer.
_AUTHOR_GAP_CHARS = 20


# Unicode punctuation that appears in real author names and must be folded to
# its ASCII equivalent before any comparison. Measured in the Retraction Watch
# Author column: U+00A0 no-break space, U+2010 hyphen, U+2011 non-breaking
# hyphen, U+2019 right single quotation mark.
#
# NFKD does not do this job. It maps U+00A0 to a space and U+2011 to U+2010,
# but leaves U+2010 and U+2019 alone — so "St‐Hilaire" and "St-Hilaire" stay
# different strings, and "O’Brien" and "O'Brien" likewise. Left unfolded they
# become separate authors who never match each other.
_PUNCTUATION_FOLD = {
    0x00A0: " ", 0x2007: " ", 0x202F: " ",       # no-break spaces
    0x2010: "-", 0x2011: "-", 0x2012: "-",       # hyphens
    0x2013: "-", 0x2014: "-", 0x2212: "-",       # dashes, minus sign
    0x2018: "'", 0x2019: "'", 0x02BC: "'",       # single quotes
    0x201C: '"', 0x201D: '"',                    # double quotes
}


def fold_punctuation(text: str) -> str:
    """Map Unicode punctuation variants onto their ASCII equivalents."""
    return (text or "").translate(_PUNCTUATION_FOLD)


def canonical_name(name: str) -> str:
    """The stored form of a proper name: ASCII punctuation, tidy whitespace.

    Used for author names (migration 007) and venue names (migration 010).
    One definition rather than one per table, because the two would drift —
    a venue canonicaliser that folded one dash variant the author one did not
    would quietly split rows that should merge, and nothing would report it.

    Accents are PRESERVED. These are display names, and "Muñoz" should read as
    written; uniqueness still treats it as equal to "Munoz" because both
    columns collate utf8mb4_0900_ai_ci, so folding here would lose the
    diacritic for no benefit.

    Whitespace is collapsed through split(), which also absorbs the tabs and
    no-break spaces that appear in the Retraction Watch Journal column.
    """
    return " ".join(fold_punctuation(name).split())


def canonical_author_name(name: str) -> str:
    """An author's stored name. See canonical_name."""
    return canonical_name(name)


def canonical_venue_name(name: str) -> str:
    """A venue's stored name. See canonical_name."""
    return canonical_name(name)


def fold_accents(text: str) -> str:
    """ASCII-fold a string, leaving case intact.

    This has to run BEFORE the surname pattern, not after. "Muñoz" holds a
    character outside [a-z], so an unfolded string matches no surname pattern
    at all and the name is never extracted — folding it afterwards is too late
    to help. docs/06 §3.3 lists transliterated names as a trap and says to
    fold rather than reject; this is where that has to happen to be true.
    """
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def author_region(text: str, *, max_chars: int = 140) -> str:
    """The leading slice of a reference that holds the author list.

    Falls back to the whole window when neither boundary is found, which is
    the old behaviour — a reference with no initials and no parenthesised year
    gives nothing better to cut on.
    """
    if not text:
        return ""
    window = text[:max_chars]

    # A quoted title, then a parenthesised year: both prove where the author
    # list ended, rather than inferring it from an initial.
    hard_stops = [
        match.start()
        for match in (_QUOTE_START_RE.search(window),
                      _PAREN_YEAR_RE.search(window))
        if match is not None
    ]
    if hard_stops:
        return window[:min(hard_stops)]

    boundary = None
    for match in _INITIAL_END_RE.finditer(window):
        if boundary is None:
            boundary = match.end()
        elif match.start() - boundary <= _AUTHOR_GAP_CHARS:
            boundary = match.end()
        else:
            break
    if boundary is None:
        return window

    # Reach past the final initial for the surname it belongs to, so that
    # "Z. Wang" keeps Wang. Only for initial-first styles: in "Wang Z." the
    # surname already sits inside the region and reaching further would take
    # the first word of the title.
    if _LEADS_WITH_INITIAL_RE.match(window):
        trailing = _TRAILING_SURNAME_RE.match(window, boundary)
        if trailing:
            boundary = trailing.end()
    return window[:boundary]


def extract_year(text: str) -> int | None:
    """Publication year from a reference string.

    Tolerant of parenthesised years, end-of-citation years, and filters out page
    ranges (e.g. 'pp. 1929-1958').
    """
    if not text:
        return None

    # 1. Parenthesised year e.g. (2019) is highest confidence
    paren = re.search(r"\((19[5-9]\d|20[0-4]\d)\)", text)
    if paren:
        return int(paren.group(1))

    candidates = list(_YEAR_RE.finditer(text))
    if not candidates:
        return None

    # Filter out page numbers: preceded by pp. or p. or hyphen
    valid = []
    for c in candidates:
        start = c.start()
        prefix = text[max(0, start - 15):start].lower()
        if re.search(r"(?:pp?\.?|pages?|vol(?:ume)?\.?\s*\d*[,.]?)\s*$", prefix):
            continue
        if re.search(r"[-–—]\s*$", prefix):
            continue
        valid.append(int(c.group(1)))

    if valid:
        return valid[-1] if len(valid) > 1 and not re.search(r"^\s*\[?\d+\]?\s*[A-Z]", text) else valid[0]
    return int(candidates[0].group(1))


def extract_title_from_quotes(text: str) -> str | None:
    """Extract title from standard academic quotation styles."""
    if not text:
        return None
    patterns = [
        r"[“\u201c](.+?)[”\u201d]",
        r"[‘\u2018]{2}(.+?)[’\u2019]{2}",
        r"\"(.+?)\"",
        r"'(?!s\b)(.+?)'",
    ]
    for p in patterns:
        m = re.search(p, text)
        if m:
            cand = m.group(1).strip(" ,.;")
            if len(cand) >= 8:
                return cand
    return None


def normalise_name(name: str) -> str:
    """Fold a name to a comparable form.

    ASCII-folds accents so "Muñoz" and "Munoz" compare equal. docs/06 §3.3
    lists transliterated names as a trap, and its guidance is to fold rather
    than reject — which is also why the author term carries only 0.25 weight.
    """
    return fold_accents(fold_punctuation(name)).lower().strip(" .,;")


def extract_surnames(text: str, *, head_chars: int = 140) -> set[str]:
    """Candidate author surnames from the author region of a reference.

    The text is accent-folded before the pattern runs, and only the author
    region is scanned. Both steps matter: without folding, accented surnames
    are invisible to the pattern; without the region bound, title and venue
    words outnumber the real names and the overlap term goes to noise.
    """
    head = fold_accents(
        fold_punctuation(author_region(text or "", max_chars=head_chars))
    )
    found = {
        normalise_name(m) for m in _SURNAME_RE.findall(head)
        if m not in _NOT_SURNAMES
    }
    return {s for s in found if len(s) >= 2}


# ---------------------------------------------------------------------------
# The three score components — docs/06 §3.2
# ---------------------------------------------------------------------------

def normalise_for_compare(text: str) -> str:
    """Fold a string to comparable tokens: ASCII, lower case, no punctuation.

    token_set_ratio splits on whitespace and compares tokens verbatim, so
    punctuation that is glued to a word makes that word a different token.
    In a real reference the title's last word is always followed by a period
    and inner words carry commas and colons, so comparing raw text scores an
    EXACT title match at 0.82 rather than 1.00 — a 0.10 loss on the
    heaviest-weighted component, applied to every reference at once.
    """
    folded = fold_accents(text or "").lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", folded).split())


def title_similarity(reference_text: str, candidate_title: str) -> float:
    """0.0-1.0 similarity, via rapidfuzz token_set_ratio.

    token_set_ratio rather than a plain character ratio because it is
    insensitive to word order and to extra surrounding text. That matters
    doubly here: the reference string contains the title PLUS authors, venue
    and year, so a straight comparison against a bare title is dominated by
    the parts that are not the title.

    Both sides are normalised first — see normalise_for_compare.
    """
    if not reference_text or not candidate_title:
        return 0.0
    reference = normalise_for_compare(reference_text)
    candidate = normalise_for_compare(candidate_title)
    if not reference or not candidate:
        return 0.0
    return fuzz.token_set_ratio(reference, candidate) / 100.0


def author_overlap(reference_surnames: set[str],
                   candidate_authors: list[str],
                   *,
                   has_et_al: bool = False) -> float:
    """Jaccard overlap of normalised surnames.

    Returns 0.0 when either side is empty. Supports primary author overlap when
    'et al.' or a subset of authors is cited.
    """
    if not reference_surnames or not candidate_authors:
        return 0.0
    candidate = {normalise_name(a) for a in candidate_authors}
    candidate = {c for c in candidate if len(c) >= 3}
    if not candidate:
        return 0.0

    # Candidate names are full display names; compare on their last token so
    # "Rajesh Kumar" matches a reference's "Kumar".
    candidate_surnames = {c.split()[-1] for c in candidate if c.split()}
    intersection = reference_surnames & candidate_surnames
    union = reference_surnames | candidate_surnames
    jaccard = len(intersection) / len(union) if union else 0.0
    if not intersection:
        return 0.0

    # When "et al." is cited or reference lists primary author(s),
    # proportion of cited authors verified: len(intersection) / len(reference_surnames)
    if has_et_al or (len(reference_surnames) <= 2 and intersection == reference_surnames):
        containment = len(intersection) / len(reference_surnames)
        return max(jaccard, containment)
    if len(intersection) >= 2 and len(candidate_surnames) > len(reference_surnames):
        containment = len(intersection) / len(reference_surnames)
        return max(jaccard, containment)
    return jaccard


def year_proximity(reference_year: int | None,
                   candidate_year: int | None) -> float:
    """1.0 exact, 0.5 within one year, 0.0 otherwise (docs/06 §3.2).

    The one-year tolerance is not slack: online-first and print publication
    routinely straddle a year boundary, so the same paper legitimately carries
    two different years in different citation styles.
    """
    if reference_year is None or candidate_year is None:
        return 0.0
    delta = abs(reference_year - candidate_year)
    if delta == 0:
        return 1.0
    if delta == 1:
        return 0.5
    return 0.0


def score_candidate(
    reference_text: str,
    candidate: dict,
    *,
    candidate_authors: list[str] | None = None,
) -> tuple[float, dict[str, float]]:
    """Score one candidate. Returns (confidence, component breakdown).

    The breakdown is returned so a low score can be EXPLAINED rather than just
    reported — "title matched but the year is four years out" is actionable,
    "61% confidence" is not.
    """
    ref_year = extract_year(reference_text)
    ref_surnames = extract_surnames(reference_text)
    has_et_al = "et al" in reference_text.lower() or "and others" in reference_text.lower()

    title = title_similarity(reference_text, candidate.get("title") or "")
    authors = author_overlap(ref_surnames, candidate_authors or [], has_et_al=has_et_al)
    year = year_proximity(ref_year, candidate.get("pub_year"))

    confidence = (
        WEIGHT_TITLE * title
        + WEIGHT_AUTHORS * authors
        + WEIGHT_YEAR * year
    )
    return round(confidence, 3), {
        "title_similarity": round(title, 3),
        "author_overlap": round(authors, 3),
        "year_proximity": round(year, 3),
    }


# ---------------------------------------------------------------------------
# The cascade
# ---------------------------------------------------------------------------

class ReferenceMatcher:
    """Resolves references to papers, local-first.

    `openalex_client` and `crossref_client` are optional. When absent — which is
    what DEMO_MODE does — the cascade runs on local data alone and references
    that need an external lookup resolve to UNVERIFIABLE. That is a coverage
    limit, honestly reported, rather than a failure.
    """

    def __init__(
        self,
        conn,
        *,
        openalex_client=None,
        crossref_client=None,
        europe_pmc_client=None,
        pubmed_client=None,
        semantic_scholar_client=None,
        openaire_client=None,
        redis_client=None,
    ):
        self._conn = conn
        self._openalex = openalex_client
        self._crossref = crossref_client
        self._europe_pmc = europe_pmc_client
        self._pubmed = pubmed_client
        self._semantic_scholar = semantic_scholar_client
        self._openaire = openaire_client
        self._redis = redis_client
        self._resolution_cache: dict[str, dict | None] = {}
        self._crossref_consecutive_timeouts = 0
        self._openalex_consecutive_timeouts = 0
        self.stats = {
            "doi_exact": 0,
            "fuzzy_title": 0,
            "crossref_biblio": 0,
            "unmatched": 0,
            "low_confidence": 0,
        }

    def _resolve_and_ingest_doi(self, doi: str) -> dict | None:
        """Fetch metadata for an unknown DOI upstream and ingest into local DB."""
        from app.repositories import paper_repo

        if self._conn is None:
            return None

        norm = normalise_doi(doi) or doi.strip().lower()
        if norm in self._resolution_cache:
            return self._resolution_cache[norm]

        # Check Redis negative cache
        if self._redis is not None:
            try:
                if self._redis.get(f"ric:cache:negative_doi:{norm}"):
                    self._resolution_cache[norm] = None
                    return None
            except Exception:
                pass

        # 1. Try OpenAlex
        if self._openalex is not None:
            try:
                work = self._openalex.get_work_by_doi(doi)
                if work and work.doi:
                    paper_id = paper_repo.ingest_paper(
                        self._conn,
                        doi=work.doi,
                        openalex_id=work.openalex_id,
                        title=work.title,
                        pub_year=work.publication_year,
                        venue_name=work.venue_name,
                        venue_issn=work.venue_issn_l,
                        article_type=work.work_type,
                    )
                    if paper_id:
                        paper = paper_repo.find_by_doi(self._conn, work.doi)
                        self._resolution_cache[norm] = paper
                        return paper
            except Exception as exc:
                logger.warning("openalex doi resolution failed for %s: %s", doi, exc)

        # 2. Try Crossref
        if self._crossref is not None:
            try:
                cwork = self._crossref.get_work(doi)
                if cwork and cwork.doi:
                    paper_id = paper_repo.ingest_paper(
                        self._conn,
                        doi=cwork.doi,
                        title=cwork.title,
                        pub_year=cwork.publication_year,
                        venue_name=cwork.venue_name,
                        venue_issn=cwork.venue_issn,
                        article_type=cwork.work_type,
                    )
                    if paper_id:
                        paper = paper_repo.find_by_doi(self._conn, cwork.doi)
                        self._resolution_cache[norm] = paper
                        return paper
            except Exception as exc:
                logger.warning("crossref doi resolution failed for %s: %s", doi, exc)

        # 3. Try Europe PMC
        if self._europe_pmc is not None:
            try:
                pub = self._europe_pmc.search_by_doi(doi)
                if pub and pub.doi:
                    paper_id = paper_repo.ingest_paper(
                        self._conn,
                        doi=pub.doi,
                        title=pub.title,
                        pub_year=pub.publication_year,
                        venue_name=pub.venue_name,
                        venue_issn=pub.venue_issn,
                        article_type="journal-article",
                    )
                    if paper_id:
                        paper = paper_repo.find_by_doi(self._conn, pub.doi)
                        self._resolution_cache[norm] = paper
                        return paper
            except Exception as exc:
                logger.warning("europe_pmc doi resolution failed for %s: %s", doi, exc)

        # 4. Try PubMed
        if self._pubmed is not None:
            try:
                art = self._pubmed.search_by_doi(doi)
                if art and art.doi:
                    paper_id = paper_repo.ingest_paper(
                        self._conn,
                        doi=art.doi,
                        title=art.title,
                        pub_year=art.publication_year,
                        venue_name=art.journal,
                        venue_issn=art.issn,
                        article_type="journal-article",
                    )
                    if paper_id:
                        paper = paper_repo.find_by_doi(self._conn, art.doi)
                        self._resolution_cache[norm] = paper
                        return paper
            except Exception as exc:
                logger.warning("pubmed doi resolution failed for %s: %s", doi, exc)

        # 5. Try Semantic Scholar
        if self._semantic_scholar is not None:
            try:
                s2paper = self._semantic_scholar.get_paper_by_doi(doi)
                if s2paper and s2paper.doi:
                    paper_id = paper_repo.ingest_paper(
                        self._conn,
                        doi=s2paper.doi,
                        title=s2paper.title,
                        pub_year=s2paper.publication_year,
                        venue_name=s2paper.venue,
                        article_type="journal-article",
                    )
                    if paper_id:
                        paper = paper_repo.find_by_doi(self._conn, s2paper.doi)
                        self._resolution_cache[norm] = paper
                        return paper
            except Exception as exc:
                logger.warning("semantic_scholar doi resolution failed for %s: %s", doi, exc)

        self._resolution_cache[norm] = None
        if self._redis is not None:
            try:
                self._redis.setex(f"ric:cache:negative_doi:{norm}", 3600, "1")
            except Exception:
                pass
        return None

    def match(self, reference_text: str) -> MatchResult:
        """Run the cascade for one reference."""
        from app.repositories import paper_repo

        # -- 1. DOI in the text, resolved locally. Free and exact. ---------
        doi = first_doi(reference_text)
        if doi:
            norm = normalise_doi(doi) or doi.strip().lower()
            if norm in self._resolution_cache:
                cached_paper = self._resolution_cache[norm]
                if cached_paper:
                    self.stats["doi_exact"] += 1
                    return MatchResult(
                        paper_id=cached_paper["paper_id"],
                        confidence=DOI_EXACT_CONFIDENCE,
                        method=MatchMethod.DOI_EXACT,
                        candidate_title=cached_paper.get("title"),
                        candidate_doi=cached_paper.get("doi"),
                        score_parts={"doi_exact": 1.0},
                    )

            paper = paper_repo.find_by_doi(self._conn, doi)
            if paper:
                self._resolution_cache[norm] = paper
                self.stats["doi_exact"] += 1
                return MatchResult(
                    paper_id=paper["paper_id"],
                    confidence=DOI_EXACT_CONFIDENCE,
                    method=MatchMethod.DOI_EXACT,
                    candidate_title=paper.get("title"),
                    candidate_doi=paper.get("doi"),
                    score_parts={"doi_exact": 1.0},
                )
            # If not in local DB, attempt resolution upstream via available clients
            if self._conn is not None and any((self._openalex, self._crossref, self._europe_pmc, self._pubmed, self._semantic_scholar)):
                paper = self._resolve_and_ingest_doi(doi)
                if paper:
                    self.stats["doi_exact"] += 1
                    return MatchResult(
                        paper_id=paper["paper_id"],
                        confidence=DOI_EXACT_CONFIDENCE,
                        method=MatchMethod.DOI_EXACT,
                        candidate_title=paper.get("title"),
                        candidate_doi=paper.get("doi"),
                        score_parts={"doi_exact": 1.0},
                    )

            # A DOI we have never seen is not a failure — it is a paper outside
            # our corpus. Fall through to title matching, which may still find
            # it under a different identifier.

        # -- 2. Local full-text candidates, scored precisely ----------------
        best = self._best_local_candidate(reference_text)
        if best is not None:
            result, confident = best
            if confident:
                self.stats["fuzzy_title"] += 1
                return result
            # Keep it as the fallback: a weak match still tells the user WHICH
            # paper we suspected, which is more useful than "no match".
            self.stats["low_confidence"] += 1
            weak = result
        else:
            weak = None

        # -- 3. Crossref bibliographic search (skipped offline) -------------
        if self._crossref is not None:
            remote = self._match_via_crossref(reference_text)
            if remote is not None:
                self.stats["crossref_biblio"] += 1
                return remote

        # -- 4. OpenAlex bibliographic search (skipped offline) -------------
        if self._openalex is not None:
            remote = self._match_via_openalex(reference_text)
            if remote is not None:
                self.stats["crossref_biblio"] += 1
                return remote

        if weak is not None:
            return weak

        if self._redis is not None:
            try:
                import hashlib
                ref_hash = hashlib.sha256(reference_text.strip().lower().encode("utf-8")).hexdigest()[:32]
                self._redis.setex(f"ric:cache:negative_title:{ref_hash}", 3600, "1")
            except Exception:
                pass

        self.stats["unmatched"] += 1
        return MatchResult.unmatched()

    def _best_local_candidate(self, reference_text: str):
        """Highest-scoring local candidate. Returns (result, is_confident)."""
        from app.repositories import paper_repo

        candidates = paper_repo.search_by_title(self._conn, reference_text)
        if not candidates:
            return None

        authors = paper_repo.authors_for_papers(
            self._conn, [c["paper_id"] for c in candidates]
        )

        scored = []
        for candidate in candidates:
            confidence, parts = score_candidate(
                reference_text, candidate,
                candidate_authors=authors.get(candidate["paper_id"], []),
            )
            scored.append((confidence, parts, candidate))

        confidence, parts, candidate = max(scored, key=lambda t: t[0])
        result = MatchResult(
            paper_id=candidate["paper_id"],
            confidence=confidence,
            method=MatchMethod.FUZZY_TITLE,
            candidate_title=candidate.get("title"),
            candidate_doi=candidate.get("doi"),
            score_parts=parts,
        )
        return result, confidence >= MATCH_CONFIDENCE_THRESHOLD

    def _match_via_crossref(self, reference_text: str) -> MatchResult | None:
        """Resolve through Crossref, then require the DOI to exist locally.

        Crossref returning a candidate is not a match on its own: the pipeline
        needs a local paper_id to write a report_item against. So a Crossref
        hit is only usable once its DOI resolves in our own table, which keeps
        the foreign key honest and means a remote match still costs nothing to
        re-check later.
        """
        from app.repositories import paper_repo

        if self._crossref_consecutive_timeouts >= 2:
            return None

        import hashlib
        ref_hash = hashlib.sha256(reference_text.strip().lower().encode("utf-8")).hexdigest()[:32]
        if self._redis is not None:
            try:
                if self._redis.get(f"ric:cache:negative_title:{ref_hash}"):
                    return None
            except Exception:
                pass

        quoted = extract_title_from_quotes(reference_text)
        candidates = []
        timed_out = False
        if quoted and hasattr(self._crossref, "query_title"):
            try:
                candidates = self._crossref.query_title(quoted, rows=3)
                self._crossref_consecutive_timeouts = 0
            except Exception as exc:
                exc_str = str(exc).lower()
                if "timed out" in exc_str or "readtimeout" in exc_str or "timeout" in exc_str:
                    self._crossref_consecutive_timeouts += 1
                    timed_out = True
                logger.warning("crossref title lookup failed: %s", exc)

        def _evaluate(works):
            for work in works:
                if not work.doi:
                    continue
                paper = paper_repo.find_by_doi(self._conn, work.doi)
                if paper is None and self._conn is not None:
                    try:
                        paper_id = paper_repo.ingest_paper(
                            self._conn,
                            doi=work.doi,
                            title=work.title or "Untitled",
                            pub_year=work.publication_year,
                            venue_name=work.venue_name,
                            venue_issn=work.venue_issn,
                            article_type=work.work_type,
                        )
                        if paper_id:
                            paper = paper_repo.find_by_doi(self._conn, work.doi)
                    except Exception as exc:
                        logger.warning("failed to ingest crossref candidate %s: %s", work.doi, exc)

                if paper is None:
                    continue
                confidence, parts = score_candidate(
                    reference_text,
                    {"title": work.title, "pub_year": work.publication_year},
                    candidate_authors=work.author_surnames,
                )
                if confidence >= MATCH_CONFIDENCE_THRESHOLD:
                    self._crossref_consecutive_timeouts = 0
                    return MatchResult(
                        paper_id=paper["paper_id"],
                        confidence=confidence,
                        method=MatchMethod.CROSSREF_BIBLIO,
                        candidate_title=work.title,
                        candidate_doi=work.doi,
                        score_parts=parts,
                    )
            return None

        hit = _evaluate(candidates)
        if hit is not None:
            return hit

        # If title search just timed out, do not hammer bibliographic search on the same unreachable upstream
        if not timed_out and self._crossref_consecutive_timeouts < 2:
            try:
                biblio = self._crossref.query_bibliographic(reference_text, rows=3)
                self._crossref_consecutive_timeouts = 0
                hit = _evaluate(biblio)
                if hit is not None:
                    return hit
            except Exception as exc:
                exc_str = str(exc).lower()
                if "timed out" in exc_str or "readtimeout" in exc_str or "timeout" in exc_str:
                    self._crossref_consecutive_timeouts += 1
                logger.warning("crossref bibliographic lookup failed: %s", exc)
        return None

    def _match_via_openalex(self, reference_text: str) -> MatchResult | None:
        """Resolve through OpenAlex search, requiring DOI to exist/ingest locally."""
        from app.repositories import paper_repo

        if self._openalex is None or self._conn is None:
            return None

        if self._openalex_consecutive_timeouts >= 2:
            return None

        import hashlib
        ref_hash = hashlib.sha256(reference_text.strip().lower().encode("utf-8")).hexdigest()[:32]
        if self._redis is not None:
            try:
                if self._redis.get(f"ric:cache:negative_title:{ref_hash}"):
                    return None
            except Exception:
                pass

        def _evaluate(works):
            for work in works:
                if not work.doi:
                    continue
                norm = normalise_doi(work.doi)
                if not norm:
                    continue
                paper = paper_repo.find_by_doi(self._conn, norm)
                if paper is None:
                    try:
                        paper_id = paper_repo.ingest_paper(
                            self._conn,
                            doi=norm,
                            openalex_id=work.openalex_id,
                            title=work.title,
                            pub_year=work.publication_year,
                            venue_name=work.venue_name,
                            venue_issn=work.venue_issn_l,
                            article_type=work.work_type,
                        )
                        if paper_id:
                            paper = paper_repo.find_by_doi(self._conn, norm)
                    except Exception as exc:
                        logger.warning("failed to ingest openalex candidate %s: %s", norm, exc)

                if paper is None:
                    continue

                confidence, parts = score_candidate(
                    reference_text,
                    {"title": work.title, "pub_year": work.publication_year},
                    candidate_authors=work.author_surnames,
                )
                if confidence >= MATCH_CONFIDENCE_THRESHOLD:
                    self._openalex_consecutive_timeouts = 0
                    return MatchResult(
                        paper_id=paper["paper_id"],
                        confidence=confidence,
                        method=MatchMethod.CROSSREF_BIBLIO,
                        candidate_title=work.title,
                        candidate_doi=norm,
                        score_parts=parts,
                    )
            return None

        quoted = extract_title_from_quotes(reference_text)
        timed_out = False
        if quoted:
            try:
                candidates = self._openalex.search_works(quoted, limit=3)
                self._openalex_consecutive_timeouts = 0
                hit = _evaluate(candidates)
                if hit is not None:
                    return hit
            except Exception as exc:
                exc_str = str(exc).lower()
                if "timed out" in exc_str or "readtimeout" in exc_str or "timeout" in exc_str:
                    self._openalex_consecutive_timeouts += 1
                    timed_out = True
                logger.warning("openalex title search failed: %s", exc)

        if not timed_out and self._openalex_consecutive_timeouts < 2:
            try:
                candidates = self._openalex.search_works(reference_text, limit=3)
                self._openalex_consecutive_timeouts = 0
                return _evaluate(candidates)
            except Exception as exc:
                exc_str = str(exc).lower()
                if "timed out" in exc_str or "readtimeout" in exc_str or "timeout" in exc_str:
                    self._openalex_consecutive_timeouts += 1
                logger.warning("openalex bibliographic lookup failed: %s", exc)
        return None
