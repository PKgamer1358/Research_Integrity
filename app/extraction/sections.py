"""Locate the references section inside a pasted manuscript.

docs/04 §4.2 Stage 1 lists this between "accept pasted text" and "split into
individual reference strings", and until now it was missing: extract()
assumed the input WAS a reference list. Paste a whole paper and the body
prose gets split into fragments that each resolve to nothing, so a user who
pasted their manuscript — the obvious thing to do — got a report full of
UNVERIFIABLE entries made out of their own sentences.

THE HARD PART IS NOT FINDING THE HEADING, IT IS KNOWING WHEN NOT TO TRUST IT.
Three traps, all handled below:

  * "references" occurs in body prose constantly — "our references follow
    the conventions of", "see the references cited in [12]". A heading is a
    SHORT LINE OF ITS OWN, so the pattern is anchored to a line and the line
    is length-limited.

  * The references section is usually not the last thing in the document.
    Appendices, author contributions, funding statements, figure captions and
    supplementary material all follow it, and sweeping them in produces
    fragments that look like references and are not.

  * A heading can appear more than once: a paper that discusses citation
    practice, or a compiled volume. The LAST plausible one wins, because
    that is where a bibliography lives.

WHEN NOTHING IS FOUND the whole input is returned unchanged, which keeps a
pasted bare reference list working exactly as before. But if the input also
LOOKS like a document — long prose, section headings, no reference markers —
that is reported rather than silently shredded, so the caller can tell the
user what went wrong instead of inventing forty references from their
introduction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# A heading has to be a line of its own, and a short one. "References" inside
# a sentence is prose; "References" alone on a line is a heading.
#
# The optional leading ordinal covers "7. References", "VII. REFERENCES" and
# "Section 7: References", all of which occur in real papers. The optional
# trailing punctuation covers "References:" and a stray page number.
_HEADING_WORDS = (
    r"references?"
    r"|bibliography"
    r"|works\s+cited"
    r"|literature\s+cited"
    r"|cited\s+literature"
    r"|reference\s+list"
    r"|list\s+of\s+references"
)

_HEADING_RE = re.compile(
    r"^[ \t]*"
    r"(?:#{1,6}\s*)?"                              # Markdown headings e.g. ## References
    r"(?:(?:section|chapter)\s+)?"                 # "Section 7: References"
    # "7." / "VII." / "Section 7:" — the colon belongs here, not only after
    # the word, because "Section 7: References" puts it before.
    r"(?:[0-9]{1,2}|[IVXLC]{1,6})?[.):]?[ \t]*"
    r"(?:\*{1,2})?"                                # Markdown bold e.g. **References**
    r"(?:" + _HEADING_WORDS + r")"
    r"(?:\*{1,2})?"
    r"[ \t]*[:.—-]?[ \t]*$",                  # trailing colon or dash
    re.IGNORECASE | re.MULTILINE,
)

# A heading line longer than this is prose that happens to start with the
# word. Generous enough for "LIST OF REFERENCES AND FURTHER READING".
MAX_HEADING_LINE_CHARS = 60

# Sections that commonly FOLLOW the bibliography. Everything from here on is
# dropped, because an appendix or a set of figure captions splits into
# fragments that look like references and are not.
_TERMINATOR_RE = re.compile(
    r"^[ \t]*"
    r"(?:(?:appendix|appendices)(?:\s+[A-Z0-9]{1,3})?"
    r"|supplementary(?:\s+(?:material|information|data|table|figure)s?)?"
    r"|supporting\s+information"
    r"|author\s+(?:contributions?|biographies|information|details)"
    r"|about\s+the\s+authors?"
    r"|conflicts?\s+of\s+interest"
    r"|competing\s+interests?"
    r"|declaration\s+of\s+(?:interest|competing)"
    r"|funding(?:\s+(?:statement|information))?"
    r"|ethics\s+(?:statement|approval)"
    r"|data\s+availability(?:\s+statement)?"
    r"|(?:figure|table)\s+captions?"
    r"|list\s+of\s+(?:figures|tables)"
    r"|abbreviations"
    r"|glossary"
    r"|biographies?"
    r")"
    # An optional SUBTITLE after a colon or dash. Real headings carry one:
    # "Appendix A: Proofs", "Supplementary Material — Tables". Requiring the
    # line to end right after the word left "Appendix A: Proofs" unmatched,
    # so the appendix was swept into the bibliography and its first line
    # ended up glued to the last reference.
    #
    # Length-capped so it stays a heading. Without the cap, "Funding was
    # provided by a grant from ..." — a sentence, not a heading — would
    # terminate the references section early and silently drop the tail of
    # the bibliography, which is the more damaging error.
    r"(?:[ \t]*[:.—-][ \t]*[^\n]{0,60})?"
    r"[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# Headings that mark the FRONT of a paper. Their presence is what tells us a
# bare-looking input is really a document, so a failure to find the
# bibliography can be reported instead of guessed at.
_DOCUMENT_SECTION_RE = re.compile(
    r"^[ \t]*"
    r"(?:(?:[0-9]{1,2}|[IVXLC]{1,6})[.)]?[ \t]*)?"
    r"(?:abstract"
    r"|introduction"
    r"|background"
    r"|related\s+work"
    r"|literature\s+review"
    r"|materials?\s+and\s+methods?"
    r"|methodology"
    r"|methods?"
    r"|results?"
    r"|discussion"
    r"|conclusions?"
    r"|acknowledge?ments?"
    r"|keywords?"
    r")"
    r"[ \t]*[:.]?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# A reference list is dense with these; body prose is not. Used only to
# decide whether a heading candidate is followed by an actual list.
_LIST_MARKER_RE = re.compile(r"^\s*(?:\[\d{1,3}\]|\(\d{1,3}\)|\d{1,3}[.)])\s",
                             re.MULTILINE)
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_DOI_RE = re.compile(r"10\.\d{4,9}/", re.IGNORECASE)

# Below this, a "references section" is too short to be one — most likely the
# word appeared in a heading near the end of a short document.
MIN_SECTION_CHARS = 40


@dataclass(frozen=True)
class SectionResult:
    """Where the references were found, and what was discarded."""

    text: str
    strategy: str                  # 'heading' | 'whole_input'
    heading: str | None = None
    body_chars_dropped: int = 0
    tail_chars_dropped: int = 0
    tail_heading: str | None = None
    looks_like_document: bool = False

    @property
    def found_heading(self) -> bool:
        return self.strategy == "heading"

    @property
    def is_unsliced_document(self) -> bool:
        """A document whose bibliography could not be located.

        The one state the caller must handle separately: splitting this input
        would turn the author's own prose into references. docs/08 §10 wants
        that explained, not guessed at.
        """
        return self.looks_like_document and not self.found_heading


def looks_like_document(text: str) -> bool:
    """Whether this input is a manuscript rather than a bare reference list.

    Two independent signals, because either alone misfires: a reference list
    contains no Abstract/Introduction headings, and a manuscript contains long
    prose paragraphs that no reference ever matches. A short list of long
    references would trip the second on its own, which is why both are
    required to be weighed rather than just one.
    """
    if not text:
        return False

    has_front_matter = _DOCUMENT_SECTION_RE.search(text) is not None

    # The longest run of text with no line break. References wrap, but each
    # entry is short; a manuscript paragraph pasted from a PDF is often one
    # very long line.
    longest_line = max((len(line) for line in text.splitlines()), default=0)

    # Prose density: lines that are long AND carry no year and no DOI are
    # almost certainly body text.
    prose_lines = sum(
        1 for line in text.splitlines()
        if len(line) > 200 and not _YEAR_RE.search(line)
        and not _DOI_RE.search(line)
    )

    return has_front_matter or longest_line > 1200 or prose_lines >= 3


def _looks_like_a_list(text: str) -> bool:
    """Whether a slice actually reads as a bibliography.

    Guards against a heading matched in the wrong place: the word "References"
    can head a short discussion rather than a list. Either numbered markers
    or a decent density of years will do — author-year styles have no markers
    at all, so requiring them would reject half of the humanities.
    """
    if len(text) < MIN_SECTION_CHARS:
        return False
    if len(_LIST_MARKER_RE.findall(text)) >= 2:
        return True
    years = len(_YEAR_RE.findall(text))
    if years >= 2:
        return True
    return bool(_DOI_RE.search(text))


def locate_references_section(raw: str) -> SectionResult:
    """Slice the references section out of a pasted document.

    Returns the whole input when no heading is found, so a pasted bare
    reference list is unaffected.
    """
    if not raw or not raw.strip():
        return SectionResult(text=raw or "", strategy="whole_input")

    is_document = looks_like_document(raw)

    # Candidate headings, LAST first: a bibliography sits at the end, and a
    # paper that happens to discuss references earlier should not win.
    candidates = [
        match for match in _HEADING_RE.finditer(raw)
        if len(match.group(0).strip()) <= MAX_HEADING_LINE_CHARS
    ]

    for match in reversed(candidates):
        after = raw[match.end():]

        # Trim a trailing section — appendix, funding, figure captions.
        tail = _TERMINATOR_RE.search(after)
        tail_heading = None
        tail_dropped = 0
        if tail is not None:
            tail_heading = tail.group(0).strip()
            tail_dropped = len(after) - tail.start()
            after = after[:tail.start()]

        if not _looks_like_a_list(after):
            # This heading was prose, or headed something that is not a list.
            # Try an earlier one.
            continue

        return SectionResult(
            text=after,
            strategy="heading",
            heading=match.group(0).strip(),
            body_chars_dropped=match.start(),
            tail_chars_dropped=tail_dropped,
            tail_heading=tail_heading,
            looks_like_document=is_document,
        )

    return SectionResult(
        text=raw,
        strategy="whole_input",
        looks_like_document=is_document,
    )
