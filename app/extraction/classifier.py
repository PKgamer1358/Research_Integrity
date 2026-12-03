"""Reference Type Classification Engine (13 scholarly & non-scholarly categories).

Classifies every extracted reference BEFORE routing it into type-specific
verification, using weighted multi-signal evidence:
  - Identifiers (DOI, arXiv, PMID, PMCID, ISBN, Standard ID, Patent ID)
  - Citation structure (vol./no./pp., quoted title, Proceedings/Journal)
  - URL & domain patterns (including bare www.domain and [Online]. Available:)
  - Repository / dataset / software / thesis / organization indicators

Maps each rich `ReferenceCategory` to the MySQL `RefType` ENUM
('article','book','chapter','thesis','standard','web','dataset','unknown')
while preserving the exact category, confidence, and evidence signals.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from app.matching.doi import extract_identifiers


class ReferenceCategory(StrEnum):
    JOURNAL_ARTICLE = "JOURNAL_ARTICLE"
    CONFERENCE_PAPER = "CONFERENCE_PAPER"
    BOOK = "BOOK"
    BOOK_CHAPTER = "BOOK_CHAPTER"
    THESIS = "THESIS"
    DATASET = "DATASET"
    WEBSITE = "WEBSITE"
    ORGANIZATION_REPORT = "ORGANIZATION_REPORT"
    STANDARD = "STANDARD"
    PREPRINT = "PREPRINT"
    PATENT = "PATENT"
    SOFTWARE = "SOFTWARE"
    OTHER = "OTHER"


SCHOLARLY_RETRACTABLE_CATEGORIES: frozenset[ReferenceCategory] = frozenset({
    ReferenceCategory.JOURNAL_ARTICLE,
    ReferenceCategory.CONFERENCE_PAPER,
    ReferenceCategory.PREPRINT,
})


@dataclass(frozen=True)
class ClassificationResult:
    category: ReferenceCategory
    db_ref_type: str
    confidence: float
    signals: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    extracted_year: int | None = None
    organization_or_author: str | None = None
    title_hint: str | None = None

    @property
    def is_retractable(self) -> bool:
        return self.category in SCHOLARLY_RETRACTABLE_CATEGORIES


_URL_RE = re.compile(
    r"(?:https?://[^\s<>\"'\)\]]+|www\.[a-z0-9.-]+\.[a-z]{2,}(?:/[^\s<>\"'\)\]]*)?)",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")
_QUOTED_TITLE_RE = re.compile(
    r"(?:[“\"]([^”\"]{6,})[”\"]|(?<!\w)['‘]([^'’]{6,})['’](?!s\b))"
)

_SCHOLARLY_JOURNAL_HOST_RE = re.compile(
    r"(?:sciencedirect\.com/science/article/|ieeexplore\.ieee\.org/document/|"
    r"link\.springer\.com/article/|dl\.acm\.org/doi/|onlinelibrary\.wiley\.com/doi/|"
    r"tandfonline\.com/doi/|nature\.com/articles/|science\.org/doi/)",
    re.IGNORECASE,
)
_SCHOLARLY_CHAPTER_HOST_RE = re.compile(
    r"link\.springer\.com/chapter/",
    re.IGNORECASE,
)
_OPENREVIEW_PAPER_RE = re.compile(
    r"openreview\.net/(?:forum|pdf)\?id=[A-Za-z0-9_\-]+",
    re.IGNORECASE,
)

_SOFTWARE_HOST_RE = re.compile(
    r"(?:github\.com|gitlab\.com|bitbucket\.org|pypi\.org|npmjs\.com|sourceforge\.net|cran\.r-project\.org)/",
    re.IGNORECASE,
)
_SOFTWARE_TEXT_RE = re.compile(
    r"\b(?:software|python\s+package|library|source\s+code|git\s+repository|version\s+v?\d+\.\d+|v\d+\.\d+\.\d+)\b",
    re.IGNORECASE,
)
_DATASET_RE = re.compile(
    r"\b(?:data\s?set|zenodo|figshare|dryad|dataverse|kaggle|huggingface\.co/datasets|"
    r"daisee|imagenet|uci\s+machine\s+learning\s+repository|mnist|cifar)\b",
    re.IGNORECASE,
)
_STANDARD_RE = re.compile(
    r"\b(?:ISO(?:/IEC)?|IEC|IEEE\s+Std\.?|ASTM|BS\s+EN|DIN|RFC|ANSI|ITU-[TR]|W3C)\b[\s:\-]*\d",
    re.IGNORECASE,
)
_PATENT_RE = re.compile(
    r"\b(?:U\.?S\.?\s+Patent|Patent\s+(?:No\.?|Application)|EP\s*\d{6,}|WO\s*\d{4}/?\d+|CN\s*\d{6,})\b",
    re.IGNORECASE,
)
_THESIS_RE = re.compile(
    r"\b(?:ph\.?d\.?|doctoral|master'?s|m\.?sc\.?|m\.?tech\.?|b\.?tech\.?)\b.{0,35}\b(?:thesis|dissertation)\b"
    r"|\b(?:thesis|dissertation)\b",
    re.IGNORECASE,
)
_CHAPTER_RE = re.compile(
    r"\bin[:\s]+.{0,60}\b(?:ed(?:s|itors?)?\.?|\(ed)",
    re.IGNORECASE,
)
_BOOK_RE = re.compile(
    r"\b(?:\d+(?:st|nd|rd|th)\s+ed(?:ition|\.)|ISBN(?:-1[03])?\b|"
    r"(?:university\s+press|mit\s+press|cambridge\s+press|oxford\s+press))\b",
    re.IGNORECASE,
)
_PUBLISHER_RE = re.compile(
    r"\b(?:springer|wiley|elsevier|routledge|pearson|mcgraw-hill|addison-wesley|o'reilly|crc\s+press|sage\s+publications)\b",
    re.IGNORECASE,
)
_ORG_REPORT_RE = re.compile(
    r"\b(?:technical\s+report|tech\.?\s+rep\.?|working\s+paper|white\s+paper|annual\s+report|"
    r"policy\s+brief|research\s+report)\b",
    re.IGNORECASE,
)
_CONF_RE = re.compile(
    r"\b(?:proceedings\s+of|proc\.?\s+(?:of|the|ieee|acm)|conference\s+on|symposium\s+on|"
    r"workshop\s+on|neurips|icml|iclr|cvpr|iccv|eccv|aaai|ijcai|acl|emnlp|sigir|kdd|www\s+conf)\b",
    re.IGNORECASE,
)
_JOURNAL_RE = re.compile(
    r"\b(?:transactions\s+on|trans\.|journal\s+of|\bj\.\s+[a-z]+|rev\.\s+educ\.|review\s+of|"
    r"annals\s+of|letters|communications\s+of|vol\.?\s*\d+|no\.?\s*\d+|pp\.?\s*\d+[\-–]\d+)\b",
    re.IGNORECASE,
)
_PREPRINT_RE = re.compile(
    r"\b(?:arxiv|biorxiv|medrxiv|ssrn|techrxiv|preprint)\b",
    re.IGNORECASE,
)
_WEB_INDICATOR_RE = re.compile(
    r"(?:\[\s*online\s*\]|\bavailable\s*:|\bavailable\s+(?:at|from)\b|\baccessed\b|\bretrieved\s+(?:from|on)\b)",
    re.IGNORECASE,
)


def extract_urls(text: str) -> list[str]:
    """Extract normalized http(s) and bare www. URLs (excluding bare doi.org links)."""
    if not text:
        return []
    found: list[str] = []
    for raw in _URL_RE.findall(text):
        cleaned = raw.rstrip(".,;:'\")>]")
        low = cleaned.lower()
        if "doi.org/" in low:
            continue
        if low.startswith("www."):
            cleaned = f"https://{cleaned}"
        if cleaned not in found:
            found.append(cleaned)
    return found


def _extract_org_or_author(text: str) -> str | None:
    head = (text or "").strip()
    if not head:
        return None
    # Split before year or [Online] or quoted title
    m = re.split(r"\(\d{4}\)|\[\s*online\s*\]|[“\"]|,\s*['‘]", head, maxsplit=1, flags=re.IGNORECASE)
    cand = m[0].strip(" .,;:-")
    return cand[:120] if cand else None


def _category_to_db_ref_type(cat: ReferenceCategory) -> str:
    mapping = {
        ReferenceCategory.JOURNAL_ARTICLE: "article",
        ReferenceCategory.CONFERENCE_PAPER: "article",
        ReferenceCategory.PREPRINT: "article",
        ReferenceCategory.BOOK: "book",
        ReferenceCategory.BOOK_CHAPTER: "chapter",
        ReferenceCategory.THESIS: "thesis",
        ReferenceCategory.STANDARD: "standard",
        ReferenceCategory.DATASET: "dataset",
        ReferenceCategory.WEBSITE: "web",
        ReferenceCategory.ORGANIZATION_REPORT: "web",
        ReferenceCategory.SOFTWARE: "web",
        ReferenceCategory.PATENT: "standard",
        ReferenceCategory.OTHER: "unknown",
    }
    return mapping[cat]


def classify_reference(text: str) -> ClassificationResult:
    """Classify a single reference string into a structured ReferenceCategory."""
    raw = (text or "").strip()
    ids = extract_identifiers(raw)
    urls = extract_urls(raw)
    ym = _YEAR_RE.search(raw)
    year = int(ym.group(1)) if ym else None
    qm = _QUOTED_TITLE_RE.search(raw)
    title_hint = (qm.group(1) or qm.group(2)).strip(" ,.") if qm else None
    org_or_author = _extract_org_or_author(raw)
    has_scholarly_cit_shape = bool((title_hint or year) and org_or_author)

    scores: dict[ReferenceCategory, float] = {cat: 0.0 for cat in ReferenceCategory}
    signals: dict[ReferenceCategory, list[str]] = {cat: [] for cat in ReferenceCategory}

    def add(cat: ReferenceCategory, weight: float, reason: str) -> None:
        scores[cat] += weight
        signals[cat].append(reason)

    # 1. Scholarly identifiers
    if ids["arxiv"]:
        add(ReferenceCategory.PREPRINT, 0.90, f"arXiv:{ids['arxiv']}")
    if ids["pmid"] or ids["pmcid"]:
        add(ReferenceCategory.JOURNAL_ARTICLE, 0.85, "PMID/PMCID identifier")
    if ids["doi"]:
        add(ReferenceCategory.JOURNAL_ARTICLE, 0.55, f"DOI:{ids['doi']}")

    # 2. Explicit non-journal scholarly/technical types
    if _STANDARD_RE.search(raw):
        add(ReferenceCategory.STANDARD, 0.95, "standard identifier (ISO/IEEE Std/RFC/ASTM)")
    if _PATENT_RE.search(raw):
        add(ReferenceCategory.PATENT, 0.95, "patent identifier")
    if _THESIS_RE.search(raw):
        add(ReferenceCategory.THESIS, 0.92, "thesis/dissertation marker")
    if _DATASET_RE.search(raw):
        add(ReferenceCategory.DATASET, 1.65, "dataset repository/keyword")
    if _SOFTWARE_HOST_RE.search(raw):
        add(ReferenceCategory.SOFTWARE, 0.90, "software repository host")
    elif _SOFTWARE_TEXT_RE.search(raw) and not _JOURNAL_RE.search(raw):
        add(ReferenceCategory.SOFTWARE, 0.75, "software/version marker")

    # 3. Book chapter & book
    if _CHAPTER_RE.search(raw):
        add(ReferenceCategory.BOOK_CHAPTER, 0.90, "edited volume 'In: ... (Ed.)'")
    if _BOOK_RE.search(raw):
        add(ReferenceCategory.BOOK, 0.82, "edition/ISBN/university press")
    elif _PUBLISHER_RE.search(raw) and not _JOURNAL_RE.search(raw) and not _CONF_RE.search(raw):
        add(ReferenceCategory.BOOK, 0.65, "book publisher without journal markers")

    # 4. Organization report
    if _ORG_REPORT_RE.search(raw):
        add(ReferenceCategory.ORGANIZATION_REPORT, 0.85, "technical/working/annual report")

    # 5. Preprint, conference, journal structure & scholarly host supporting evidence
    if _PREPRINT_RE.search(raw) and not _CONF_RE.search(raw):
        add(ReferenceCategory.PREPRINT, 0.65, "preprint server marker")
    if _OPENREVIEW_PAPER_RE.search(raw) and has_scholarly_cit_shape:
        add(ReferenceCategory.PREPRINT, 0.78, "OpenReview scholarly submission with citation metadata")
    if _CONF_RE.search(raw):
        add(ReferenceCategory.CONFERENCE_PAPER, 0.80, "conference/proceedings marker")
    if _JOURNAL_RE.search(raw):
        add(ReferenceCategory.JOURNAL_ARTICLE, 0.78, "journal/vol./no./pp. marker")
    if _SCHOLARLY_JOURNAL_HOST_RE.search(raw) and has_scholarly_cit_shape:
        add(ReferenceCategory.JOURNAL_ARTICLE, 0.70, "scholarly publisher article URL + citation metadata")
    if _SCHOLARLY_CHAPTER_HOST_RE.search(raw) and has_scholarly_cit_shape:
        add(ReferenceCategory.BOOK_CHAPTER, 0.70, "Springer chapter URL + citation metadata")

    # 6. Website indicators (explicitly down-weighted if scholarly structure is strong)
    has_web_phrase = bool(_WEB_INDICATOR_RE.search(raw))
    if has_web_phrase:
        add(ReferenceCategory.WEBSITE, 0.55, "online/available/accessed indicator")
    if urls:
        add(ReferenceCategory.WEBSITE, 0.35, f"non-DOI URL ({urls[0]})")

    # Prevent classifying a journal/conference/preprint/dataset/software paper as WEBSITE merely because it has a URL
    scholarly_peak = max(
        scores[ReferenceCategory.JOURNAL_ARTICLE],
        scores[ReferenceCategory.CONFERENCE_PAPER],
        scores[ReferenceCategory.PREPRINT],
        scores[ReferenceCategory.DATASET],
        scores[ReferenceCategory.SOFTWARE],
        scores[ReferenceCategory.STANDARD],
        scores[ReferenceCategory.THESIS],
        scores[ReferenceCategory.BOOK],
        scores[ReferenceCategory.BOOK_CHAPTER],
        scores[ReferenceCategory.PATENT],
        scores[ReferenceCategory.ORGANIZATION_REPORT],
    )
    if scholarly_peak >= 0.65:
        scores[ReferenceCategory.WEBSITE] = min(scores[ReferenceCategory.WEBSITE], 0.30)

    best_cat = max(ReferenceCategory, key=lambda c: scores[c])
    best_score = scores[best_cat]

    if best_score < 0.35:
        # Fallback: if it has a quoted title or author-year structure, treat as JOURNAL_ARTICLE; else OTHER
        if title_hint or year:
            return ClassificationResult(
                category=ReferenceCategory.JOURNAL_ARTICLE,
                db_ref_type="article",
                confidence=0.50,
                signals=["default citation structure"],
                urls=urls,
                extracted_year=year,
                organization_or_author=org_or_author,
                title_hint=title_hint,
            )
        return ClassificationResult(
            category=ReferenceCategory.OTHER,
            db_ref_type="unknown",
            confidence=0.25,
            signals=["no clear bibliographic or web markers"],
            urls=urls,
            extracted_year=year,
            organization_or_author=org_or_author,
            title_hint=title_hint,
        )

    return ClassificationResult(
        category=best_cat,
        db_ref_type=_category_to_db_ref_type(best_cat),
        confidence=round(min(1.0, best_score), 3),
        signals=signals[best_cat],
        urls=urls,
        extracted_year=year,
        organization_or_author=org_or_author,
        title_hint=title_hint,
    )
