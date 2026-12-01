"""Splits pasted text into individual references and classifies each one.

Stage 1 of the pipeline (docs/04 §4.2). Accepts plain text, BibTeX and RIS.
PDF extraction is deferred (PLAN.md §3) because it is a time-sink with its own
failure modes; the paste path covers the same ground for a submission the user
can copy.

Two parts of this are easy to get subtly wrong, and both are handled explicitly
below because docs/06 §3.3 lists them as traps that will bite:

  DE-HYPHENATION  PDF text extraction breaks words across lines as
                  "recogni-\\ntion". Joining naively yields "recogni- tion",
                  which then fails every title match for no visible reason.

  SPLIT STRATEGY  Numbered styles ([1], 1.), blank-line separation and
                  one-per-line all appear in real paste input, and a reference
                  routinely spans several lines. Splitting on newlines alone
                  shreds a multi-line entry into fragments that each match
                  nothing.

Reference TYPE is detected here rather than during matching, because it is
knowable from the reference text itself — "Smith, A Handbook of X, 3rd ed." is a
book whether or not we ever resolve it to a paper. That is why
`gate_verdict_on_match` exempts NOT_APPLICABLE.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from app.extraction.sections import SectionResult, locate_references_section


class RefType(StrEnum):
    """Mirrors the submission_reference.reference_type ENUM."""

    ARTICLE = "article"
    BOOK = "book"
    CHAPTER = "chapter"
    THESIS = "thesis"
    STANDARD = "standard"
    WEB = "web"
    DATASET = "dataset"
    UNKNOWN = "unknown"


# Types that a retraction notice does not apply to in the way it applies to a
# journal article (docs/15 §A3). These resolve to NOT_APPLICABLE, which is
# deliberately distinct from UNVERIFIABLE: we identified the reference, it is
# simply not the kind of work that gets retracted.
NON_RETRACTABLE = frozenset({
    RefType.BOOK, RefType.CHAPTER, RefType.STANDARD,
    RefType.WEB, RefType.DATASET,
})

MAX_REFERENCES = 300          # DECISIONS.md L2
MIN_REFERENCE_CHARS = 12      # shorter than this cannot carry enough to match


@dataclass(frozen=True)
class ExtractedReference:
    seq: int
    text: str
    ref_type: RefType

    @property
    def is_retractable(self) -> bool:
        return self.ref_type not in NON_RETRACTABLE


@dataclass(frozen=True)
class ExtractionResult:
    references: list[ExtractedReference]
    source_format: str              # 'plain_text' | 'bibtex' | 'ris'
    split_strategy: str
    dropped_count: int = 0

    # How the references section was located (docs/04 §4.2 stage 1). Carried
    # through so the page can tell the user what it did with their paste —
    # "we found your References heading and ignored the 34,000 characters
    # before it" is reassuring; silently discarding them is not.
    section_strategy: str = "whole_input"
    section_heading: str | None = None
    body_chars_dropped: int = 0
    tail_chars_dropped: int = 0
    tail_heading: str | None = None
    looks_like_document: bool = False

    @property
    def count(self) -> int:
        return len(self.references)

    @property
    def truncated(self) -> bool:
        return self.dropped_count > 0

    @property
    def found_references_section(self) -> bool:
        return self.section_strategy == "heading"

    @property
    def is_unsliced_document(self) -> bool:
        """A manuscript whose bibliography could not be found.

        Splitting it would turn the author's own prose into references, so
        the caller reports this rather than showing the result.
        """
        return self.looks_like_document and not self.found_references_section


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

_HYPHEN_BREAK_RE = re.compile(r"(\w)-\s*\n\s*([a-z])")
_SOFT_WRAP_RE = re.compile(r"[ \t]+")


def dehyphenate(text: str) -> str:
    """Rejoin words broken across a line break.

    Only when a hyphen is followed by a newline AND the next line starts
    lowercase. That condition matters: "Smith-\\nJones" (a surname) and
    "COVID-\\n19" must NOT be joined, and both start the next line with
    something other than a lowercase letter.
    """
    return _HYPHEN_BREAK_RE.sub(r"\1\2", text)


def normalise_input(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = dehyphenate(text)
    return text


# ---------------------------------------------------------------------------
# Format detection
# ---------------------------------------------------------------------------

_BIBTEX_ENTRY_RE = re.compile(r"@\s*\w+\s*\{", re.IGNORECASE)
_RIS_TAG_RE = re.compile(r"^(TY|AU|TI|JO|PY|DO|ER)\s{2}-", re.MULTILINE)


def detect_format(text: str) -> str:
    if _BIBTEX_ENTRY_RE.search(text):
        return "bibtex"
    if _RIS_TAG_RE.search(text):
        return "ris"
    return "plain_text"


# ---------------------------------------------------------------------------
# BibTeX
# ---------------------------------------------------------------------------

_BIBTEX_FIELD_RE = re.compile(
    r"(\w+)\s*=\s*[{\"]\s*(.*?)\s*[}\"]\s*,?\s*(?=\n\s*\w+\s*=|\n?\s*\}?\s*$)",
    re.DOTALL,
)

BIBTEX_TYPE_MAP = {
    "article": RefType.ARTICLE,
    "inproceedings": RefType.ARTICLE,
    "conference": RefType.ARTICLE,
    "book": RefType.BOOK,
    "inbook": RefType.CHAPTER,
    "incollection": RefType.CHAPTER,
    "phdthesis": RefType.THESIS,
    "mastersthesis": RefType.THESIS,
    "manual": RefType.STANDARD,
    "techreport": RefType.STANDARD,
    "online": RefType.WEB,
    "misc": RefType.UNKNOWN,
}


def _split_bibtex(text: str) -> list[tuple[str, RefType]]:
    """Split BibTeX into (flattened entry text, type).

    Entries are found by scanning for @type{ and tracking brace depth, rather
    than by regex alone — a title field containing a brace would otherwise end
    the entry early.
    """
    entries: list[tuple[str, RefType]] = []
    for match in _BIBTEX_ENTRY_RE.finditer(text):
        kind = text[match.start():match.end()].strip().lstrip("@").rstrip("{").strip()
        depth, end = 0, match.end() - 1
        for index in range(match.end() - 1, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        body = text[match.end():end]

        fields = {k.lower(): v for k, v in _BIBTEX_FIELD_RE.findall(body)}
        parts = [
            fields.get("author", ""),
            fields.get("title", ""),
            fields.get("journal") or fields.get("booktitle") or fields.get("publisher", ""),
            fields.get("year", ""),
        ]
        doi = fields.get("doi")
        if doi:
            parts.append(f"doi:{doi}")
        flattened = ". ".join(p for p in parts if p).strip()
        if flattened:
            entries.append((flattened, BIBTEX_TYPE_MAP.get(kind.lower(),
                                                           RefType.UNKNOWN)))
    return entries


# ---------------------------------------------------------------------------
# RIS
# ---------------------------------------------------------------------------

RIS_TYPE_MAP = {
    "JOUR": RefType.ARTICLE,
    "CPAPER": RefType.ARTICLE,
    "CONF": RefType.ARTICLE,
    "BOOK": RefType.BOOK,
    "CHAP": RefType.CHAPTER,
    "THES": RefType.THESIS,
    "STAND": RefType.STANDARD,
    "ELEC": RefType.WEB,
    "DATA": RefType.DATASET,
}


def _split_ris(text: str) -> list[tuple[str, RefType]]:
    """Split RIS into (flattened entry text, type). Records end at `ER  -`."""
    entries: list[tuple[str, RefType]] = []
    current: dict[str, list[str]] = {}

    def flush() -> None:
        if not current:
            return
        parts = [
            "; ".join(current.get("AU", [])),
            " ".join(current.get("TI", []) or current.get("T1", [])),
            " ".join(current.get("JO", []) or current.get("JF", []) or
                     current.get("T2", [])),
            " ".join(current.get("PY", []) or current.get("Y1", [])),
        ]
        doi = " ".join(current.get("DO", []))
        if doi:
            parts.append(f"doi:{doi}")
        flattened = ". ".join(p for p in parts if p).strip()
        kind = (current.get("TY", ["JOUR"]) or ["JOUR"])[0].strip().upper()
        if flattened:
            entries.append((flattened, RIS_TYPE_MAP.get(kind, RefType.UNKNOWN)))
        current.clear()

    for line in text.splitlines():
        match = re.match(r"^([A-Z][A-Z0-9])\s{2}-\s*(.*)$", line.strip())
        if not match:
            continue
        tag, value = match.group(1), match.group(2).strip()
        if tag == "ER":
            flush()
        elif value:
            current.setdefault(tag, []).append(value)
    flush()
    return entries


# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------

# "[1] ", "[12]"
_BRACKET_MARKER_RE = re.compile(r"^\s*\[\s*(\d{1,3})\s*\]\s*", re.MULTILINE)
# "1. ", "12) " — requires the number to start a line and be followed by a
# space, so "2020. Smith" mid-reference is not mistaken for a marker.
_NUMBER_MARKER_RE = re.compile(r"^\s*(\d{1,3})[.)]\s+", re.MULTILINE)
_BLANK_LINE_RE = re.compile(r"\n\s*\n")


def _split_plain(text: str) -> tuple[list[str], str]:
    """Split plain text into reference strings. Returns (entries, strategy).

    Strategies are tried most-specific first. An explicit numbered marker is
    strong evidence and survives multi-line entries; blank-line separation is
    the next most reliable; one-per-line is the fallback and the only one that
    cannot handle a reference spanning lines.
    """
    bracket_markers = _BRACKET_MARKER_RE.findall(text)
    if len(bracket_markers) >= 2:
        chunks = _BRACKET_MARKER_RE.split(text)
        # split() interleaves [pre, num, body, num, body, ...]
        entries = [chunks[i + 1] for i in range(1, len(chunks) - 1, 2)]
        return entries, "numbered_brackets"

    number_markers = _NUMBER_MARKER_RE.findall(text)
    if len(number_markers) >= 2:
        chunks = _NUMBER_MARKER_RE.split(text)
        entries = [chunks[i + 1] for i in range(1, len(chunks) - 1, 2)]
        return entries, "numbered_plain"

    if _BLANK_LINE_RE.search(text):
        return _BLANK_LINE_RE.split(text), "blank_line_separated"

    return text.splitlines(), "one_per_line"


# ---------------------------------------------------------------------------
# Type detection
# ---------------------------------------------------------------------------

_TYPE_PATTERNS: list[tuple[RefType, re.Pattern]] = [
    # Checked before BOOK, because a chapter reference usually also names a
    # publisher and would otherwise be classed as a book.
    (RefType.CHAPTER, re.compile(
        r"\bin[:\s]+[^.]*\b(?:ed(?:s|itors?)?\.?|\(ed)", re.IGNORECASE)),
    (RefType.THESIS, re.compile(
        r"\b(?:ph\.?d|doctoral|master'?s|m\.?sc|m\.?tech)\b.{0,30}"
        r"\b(?:thesis|dissertation)\b|\b(?:thesis|dissertation)\b",
        re.IGNORECASE)),
    (RefType.STANDARD, re.compile(
        r"\b(?:ISO|IEC|IEEE\s+Std|ASTM|BS\s+EN|DIN|RFC|ANSI)\b[\s:]*\d",
        re.IGNORECASE)),
    (RefType.DATASET, re.compile(
        r"\b(?:data\s?set|zenodo|figshare|dryad|dataverse)\b", re.IGNORECASE)),
    (RefType.BOOK, re.compile(
        r"\b(?:\d+(?:st|nd|rd|th)\s+ed(?:ition|\.)|ed\.\s|press\b|"
        r"publish(?:er|ing)\b|springer\b|wiley\b|elsevier\b|routledge\b|"
        r"ISBN)\b", re.IGNORECASE)),
    (RefType.WEB, re.compile(
        r"\b(?:accessed|retrieved|available\s+(?:at|from)|"
        r"https?://(?!(?:dx\.)?doi\.org))", re.IGNORECASE)),
]


def detect_type(text: str) -> RefType:
    """Classify one reference string.

    A DOI is checked FIRST and wins outright: a reference carrying a DOI is
    almost always a journal article or conference paper, and the heuristics
    below produce false positives on real article references — "Elsevier" in a
    publisher field would otherwise make a perfectly ordinary paper a book.
    """
    from app.matching.doi import extract_dois

    if extract_dois(text):
        return RefType.ARTICLE

    for ref_type, pattern in _TYPE_PATTERNS:
        if pattern.search(text):
            return ref_type
    return RefType.ARTICLE


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _clean_entry(text: str) -> str:
    text = _SOFT_WRAP_RE.sub(" ", text.replace("\n", " ")).strip()
    # Trailing separators left behind by splitting.
    return text.strip(" ;,").strip()


def extract(raw: str, *, max_references: int = MAX_REFERENCES) -> ExtractionResult:
    """Split pasted input into classified references.

    Returns an empty result rather than raising when nothing usable is found;
    docs/08 §10 requires that state to be designed, with an explanation of the
    likely causes and a paste fallback, not surfaced as an error.
    """
    if not raw or not raw.strip():
        return ExtractionResult([], "plain_text", "empty")

    text = normalise_input(raw)
    source_format = detect_format(text)

    # STAGE 1a — locate the references section (docs/04 §4.2).
    #
    # Only for plain text. BibTeX and RIS are already structured records with
    # explicit delimiters, so a document never arrives in those formats and
    # looking for a "References" heading inside one would be noise.
    section = SectionResult(text=text, strategy="whole_input")
    if source_format == "plain_text":
        section = locate_references_section(text)
        text = section.text

    if source_format == "bibtex":
        typed = _split_bibtex(text)
        strategy = "bibtex_entries"
    elif source_format == "ris":
        typed = _split_ris(text)
        strategy = "ris_records"
    else:
        entries, strategy = _split_plain(text)
        typed = [(e, RefType.UNKNOWN) for e in entries]

    references: list[ExtractedReference] = []
    seq = 0
    for entry, declared in typed:
        cleaned = _clean_entry(entry)
        if len(cleaned) < MIN_REFERENCE_CHARS:
            continue
        if len(references) >= max_references:
            break
        seq += 1
        # A format that declares its own type is trusted over the heuristics;
        # BibTeX @book is authoritative in a way "contains the word Springer"
        # is not.
        ref_type = (declared if declared is not RefType.UNKNOWN
                    else detect_type(cleaned))
        references.append(ExtractedReference(seq, cleaned, ref_type))

    usable_total = sum(
        1 for entry, _ in typed if len(_clean_entry(entry)) >= MIN_REFERENCE_CHARS
    )
    return ExtractionResult(
        references=references,
        source_format=source_format,
        split_strategy=strategy,
        dropped_count=max(0, usable_total - len(references)),
        section_strategy=section.strategy,
        section_heading=section.heading,
        body_chars_dropped=section.body_chars_dropped,
        tail_chars_dropped=section.tail_chars_dropped,
        tail_heading=section.tail_heading,
        looks_like_document=section.looks_like_document,
    )
