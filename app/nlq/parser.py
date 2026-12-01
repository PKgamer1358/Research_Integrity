"""Rule-based natural-language parser for the query console.

NO LANGUAGE MODEL. docs/16 §1 is explicit that this project uses none at runtime:
"Verdict explanations are generated from deterministic templates — never generated
prose. A hallucinated retraction reason would be a serious defect." The same
reasoning applies here with extra force — a model that guesses a filter wrong
produces a confidently wrong answer about retraction data.

So this is keyword and pattern matching, which buys three properties a model
cannot offer:

  DETERMINISM   the same question always yields the same SQL, so the displayed
                query is a genuine explanation rather than a plausible story.
  AUDITABILITY  every rule is readable below; nothing is learned or latent.
  HONEST GAPS   a term that matches no rule is REPORTED AS UNRECOGNISED rather
                than quietly dropped or guessed at. docs/16 Phase 6 requires
                this, and it is the same principle as UNVERIFIABLE never becoming
                CLEAN: the system says what it does not know.

The parser only ever emits ALLOWLISTED COLUMN KEYS (see allowlist.py). It never
produces a SQL fragment, and nothing a user types becomes an identifier.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.nlq.allowlist import ALLOWED_COLUMNS, clamp_limit

INTENT_LIST = "list"
INTENT_COUNT = "count"
INTENT_GROUP = "group"


@dataclass(frozen=True)
class Filter:
    """One WHERE condition, as allowlisted keys plus a value to be bound."""

    column_key: str
    op_key: str
    value: Any
    source_text: str

    def describe(self) -> str:
        column = ALLOWED_COLUMNS[self.column_key]
        readable = {
            "eq": "is", "ne": "is not", "gt": "is after", "lt": "is before",
            "gte": "is on or after", "lte": "is on or before",
            "contains": "contains",
        }[self.op_key]
        return f"{column.label} {readable} {self.value!r}"


@dataclass(frozen=True)
class ParsedQuery:
    intent: str
    filters: list[Filter] = field(default_factory=list)
    group_by: str | None = None
    limit: int | None = None
    unrecognised: list[str] = field(default_factory=list)
    matched_phrases: list[str] = field(default_factory=list)

    @property
    def understood_anything(self) -> bool:
        return bool(self.filters or self.group_by or self.intent != INTENT_LIST)

    @property
    def column_keys(self) -> set[str]:
        keys = {f.column_key for f in self.filters}
        if self.group_by:
            keys.add(self.group_by)
        return keys


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Keyword -> canonical reason text. Drawn from the 25 most frequent reasons
# measured in the real corpus (docs/design/data-inspection.md §4), so these are
# the terms a user is actually likely to ask about rather than invented examples.
REASON_KEYWORDS: dict[str, str] = {
    "paper mill": "Paper Mill",
    "papermill": "Paper Mill",
    "peer review": "Compromised Peer Review",
    "compromised peer review": "Compromised Peer Review",
    "fake peer review": "Compromised Peer Review",
    "plagiarism": "Plagiarism of/in Article",
    "plagiarised": "Plagiarism of/in Article",
    "plagiarized": "Plagiarism of/in Article",
    "duplicate image": "Duplication of/in Image",
    "image duplication": "Duplication of/in Image",
    "duplicate article": "Duplication of/in Article",
    "unreliable results": "Unreliable Results and/or Conclusions",
    "unreliable data": "Concerns/Issues about Data",
    "data concerns": "Concerns/Issues about Data",
    "rogue editor": "Rogue Editor",
    "ai generated": "Computer-Aided Content or Computer-Generated Content",
    "ai-generated": "Computer-Aided Content or Computer-Generated Content",
    "computer generated": "Computer-Aided Content or Computer-Generated Content",
    "chatgpt": "Computer-Aided Content or Computer-Generated Content",
    "author unresponsive": "Author Unresponsive",
    "forged affiliation": "False/Forged Affiliation",
    "irb": "Lack of IRB/IACUC Approval and/or Compliance",
    "ethics approval": "Lack of IRB/IACUC Approval and/or Compliance",
}

# Keyword -> retraction.nature enum value. Exactly the four values the corpus
# uses (data-inspection.md §2).
NATURE_KEYWORDS: dict[str, str] = {
    "expression of concern": "Expression of concern",
    "expressions of concern": "Expression of concern",
    "concern notice": "Expression of concern",
    "reinstated": "Reinstatement",
    "reinstatement": "Reinstatement",
    "reinstatements": "Reinstatement",
    "corrected": "Correction",
    "correction": "Correction",
    "corrections": "Correction",
    "corrigendum": "Correction",
}

GROUP_BY_KEYWORDS: dict[str, str] = {
    "by reason": "reason",
    "per reason": "reason",
    "by nature": "nature",
    "per nature": "nature",
    "by notice type": "nature",
    "by year": "year",
    "per year": "year",
    "by publication year": "year",
    "by retraction year": "retraction_year",
    "by venue": "venue",
    "per venue": "venue",
    "by journal": "venue",
    "per journal": "venue",
    "by publisher": "publisher",
    "per publisher": "publisher",
    "by article type": "article_type",
    "by type": "article_type",
}

COUNT_KEYWORDS = (
    "how many", "count of", "count ", "number of", "total number",
    "how much",
)

# Words carrying no filtering meaning. Excluded from the unrecognised report so
# it surfaces genuinely unhandled CONCEPTS rather than English grammar.
STOPWORDS = frozenset({
    "a", "an", "the", "of", "in", "on", "at", "for", "to", "from", "with",
    "and", "or", "but", "is", "are", "was", "were", "be", "been", "being",
    "show", "list", "find", "get", "give", "me", "all", "any", "some",
    "that", "which", "what", "who", "where", "when", "how", "why",
    "papers", "paper", "articles", "article", "works", "work", "publications",
    "publication", "study", "studies", "research", "please", "there", "their",
    "have", "has", "had", "do", "does", "did", "were", "about", "because",
    "due", "many", "much", "number", "total", "count", "top", "first",
    "between", "during", "than", "then", "also", "more", "most", "least",
    "retracted", "retraction", "retractions", "clean", "not", "no",
    "published", "publish", "year", "years", "since", "after", "before",
    "journal", "journals", "venue", "venues", "reason", "reasons", "nature",
    "by", "per", "type", "types", "notice", "notices",
})


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_LIMIT_RE = re.compile(r"\b(?:top|first|limit)\s+(\d{1,4})\b")
# Quote extraction uses MATCHING delimiters, tried widest-first. An earlier
# version used one character class for both the opening and closing quote, which
# meant a value containing the other quote type — `"it's here"`, or an injection
# payload like `"'; DROP TABLE paper; --"` — had its own inner quote treated as
# the delimiter, silently truncating the captured literal.
#
# Double quotes are tried before single so that a single quote inside a
# double-quoted literal is kept as content. Minimum length is 1, because `"%"` is
# a legitimate (and deliberately tested) input.
_QUOTED_PATTERNS = (
    re.compile(r'"([^"]{1,200})"'),
    re.compile("“([^”]{1,200})”"),   # smart double quotes
    re.compile(r"'([^']{1,200})'"),
    re.compile("‘([^’]{1,200})’"),   # smart single quotes
)


def _find_quoted(text: str) -> tuple[str, str] | None:
    """Return (full_match, inner_literal) for the first quoted span, or None."""
    for pattern in _QUOTED_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(0), match.group(1)
    return None
_WORD_RE = re.compile(r"[a-z][a-z\-]{1,}")


def _strip_span(text: str, phrase: str) -> str:
    """Blank out a matched phrase so later rules and the unrecognised report
    do not see it twice."""
    return text.replace(phrase, " " * len(phrase), 1)


def parse(question: str) -> ParsedQuery:
    """Turn a natural-language question into allowlisted keys and values.

    Returns a ParsedQuery carrying only column KEYS, operator KEYS and values.
    No SQL, no identifiers. Anything it could not interpret lands in
    `unrecognised` rather than being guessed at or silently dropped.
    """
    if not question or not question.strip():
        return ParsedQuery(intent=INTENT_LIST,
                           unrecognised=["(the question was empty)"])

    original = question.strip()
    working = original.lower()
    filters: list[Filter] = []
    matched: list[str] = []
    group_by: str | None = None
    limit: int | None = None

    # -- explicit row limit ("top 10") ------------------------------------
    limit_match = _LIMIT_RE.search(working)
    if limit_match:
        limit = clamp_limit(int(limit_match.group(1)))
        matched.append(limit_match.group(0))
        working = _strip_span(working, limit_match.group(0))

    # -- intent ------------------------------------------------------------
    intent = INTENT_LIST
    for keyword in COUNT_KEYWORDS:
        if keyword in working:
            intent = INTENT_COUNT
            matched.append(keyword.strip())
            working = _strip_span(working, keyword)
            break

    # -- grouping (checked before free-text venue, since "by journal" would
    #    otherwise be read as a venue name) --------------------------------
    for phrase, column_key in GROUP_BY_KEYWORDS.items():
        if phrase in working:
            group_by = column_key
            intent = INTENT_GROUP
            matched.append(phrase)
            working = _strip_span(working, phrase)
            break

    # -- notice type -------------------------------------------------------
    for phrase, nature in NATURE_KEYWORDS.items():
        if phrase in working:
            filters.append(Filter("nature", "eq", nature, phrase))
            matched.append(phrase)
            working = _strip_span(working, phrase)
            break

    # -- retraction status -------------------------------------------------
    # Negations are tested FIRST: "not retracted" contains "retracted", so
    # checking the positive form first would invert the user's meaning.
    negated = any(p in working for p in (
        "not retracted", "non-retracted", "non retracted", "never retracted",
        "no retraction", "without retraction",
    ))
    if negated:
        phrase = next(p for p in (
            "not retracted", "non-retracted", "non retracted",
            "never retracted", "no retraction", "without retraction",
        ) if p in working)
        filters.append(Filter("retracted", "eq", False, phrase))
        matched.append(phrase)
        working = _strip_span(working, phrase)
    elif any(p in working for p in ("retracted", "retraction")):
        # Only assert a status filter when no notice-type filter already
        # implies one; "expressions of concern" should not also demand
        # is_retracted = TRUE.
        if not any(f.column_key == "nature" for f in filters):
            phrase = "retracted" if "retracted" in working else "retraction"
            filters.append(Filter("retracted", "eq", True, phrase))
            matched.append(phrase)

    # -- reasons -----------------------------------------------------------
    for phrase, reason in sorted(REASON_KEYWORDS.items(),
                                 key=lambda kv: -len(kv[0])):
        if phrase in working:
            filters.append(Filter("reason", "contains", reason, phrase))
            matched.append(phrase)
            working = _strip_span(working, phrase)
            break

    # -- years, with comparison direction ---------------------------------
    year_match = _YEAR_RE.search(working)
    if year_match:
        year = int(year_match.group(1))
        before = working[:year_match.start()]
        if any(w in before for w in ("after", "since", "later than", "newer than")):
            op = "gte" if "since" in before else "gt"
        elif any(w in before for w in ("before", "earlier than", "older than",
                                       "prior to", "up to")):
            op = "lt"
        else:
            op = "eq"
        # A year next to retraction wording describes the NOTICE date, not the
        # paper's publication date — "retracted in 2023" is about the notice.
        column_key = (
            "retraction_year"
            if any(w in working for w in ("retracted in", "retraction in",
                                          "retracted during"))
            else "year"
        )
        filters.append(Filter(column_key, op, year, year_match.group(0)))
        matched.append(year_match.group(0))
        working = _strip_span(working, year_match.group(0))

    # -- quoted literal -> venue or title ---------------------------------
    quoted = _find_quoted(original)
    if quoted:
        full_match, literal = quoted
        literal = literal.strip()
        if literal:
            column_key = "title" if any(
                w in working for w in ("title", "titled", "called")
            ) else "venue"
            filters.append(Filter(column_key, "contains", literal, full_match))
            matched.append(full_match)
            working = _strip_span(working, literal.lower())

    # -- unrecognised remainder -------------------------------------------
    leftovers: list[str] = []
    for word in _WORD_RE.findall(working):
        if word in STOPWORDS or len(word) < 3:
            continue
        if word not in leftovers:
            leftovers.append(word)

    return ParsedQuery(
        intent=intent,
        filters=filters,
        group_by=group_by,
        limit=limit,
        unrecognised=leftovers,
        matched_phrases=matched,
    )
