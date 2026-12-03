"""DOI normalisation.

Every DOI entering the system passes through `normalise_doi` before it is stored
or compared (docs/15 §A1). Without a single chokepoint, the same paper arrives as
`https://doi.org/10.1234/ABC`, `doi:10.1234/abc` and `10.1234/abc.` and lands as
three distinct rows, which silently breaks both the unique index and every
retraction lookup against it.

Three facts from the real data (docs/design/data-inspection.md §3) drive the
design:

1. The Retraction Watch corpus spells "no DOI" three different ways: the empty
   string, the literal `unavailable`, and the literal `Unavailable`. All three
   must become NULL, never a stored DOI string.
2. Observed DOIs mix case freely (`10.1002/JSC.2630` alongside
   `10.1016/j.micpro.2020.103534`). The DOI specification declares the suffix
   case-insensitive, so lowercase is the canonical storage form.
3. Observed DOIs reach 68 characters, comfortably inside VARCHAR(255).
"""

from __future__ import annotations

import re

# Values that upstream sources use to mean "there is no DOI here".
# Compared after lowercasing and stripping.
_MISSING_MARKERS: frozenset[str] = frozenset({
    "",
    "unavailable",
    "not available",
    "n/a",
    "na",
    "none",
    "null",
    "-",
    "--",
})

# URL and scheme prefixes, longest first so that `https://dx.doi.org/` is matched
# before the bare `dx.doi.org/` that is a substring of it.
_URL_PREFIXES: tuple[str, ...] = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "https://www.doi.org/",
    "http://www.doi.org/",
    "doi.org/",
    "dx.doi.org/",
    "www.doi.org/",
)

# `doi:10.1234/x`, `doi: 10.1234/x`, `doi 10.1234/x`
_DOI_SCHEME_RE = re.compile(r"^doi\s*:?\s*")

# Trailing characters that are almost always sentence punctuation rather than
# part of the DOI. Brackets are handled separately because a DOI suffix can
# legitimately contain a balanced pair.
_TRAILING_PUNCTUATION: str = ".,;:'\"<>"

# A DOI is `10.` + a 4-to-9-digit registrant code + `/` + a non-empty suffix.
# Anchored at both ends: this function receives something that is meant to BE a
# DOI, not prose that happens to contain one. Pulling DOIs out of reference text
# is extraction's job, not normalisation's.
_DOI_SHAPE_RE = re.compile(r"^10\.\d{4,9}/\S+$")


def _strip_balanced_trailing_brackets(value: str) -> str:
    """Remove trailing `)` or `]` only when it has no matching opener.

    A reference list yields `(see 10.1234/abc)` where the final paren is the
    citation's, not the DOI's. But a DOI suffix may legitimately contain a
    balanced pair, as in `10.1234/abc(2020)`. Counting the openers tells the two
    cases apart instead of guessing.
    """
    while value:
        last = value[-1]
        if last == ")":
            opener, closer = "(", ")"
        elif last == "]":
            opener, closer = "[", "]"
        else:
            break
        if value.count(opener) >= value.count(closer):
            break  # balanced — the bracket belongs to the DOI
        value = value[:-1]
    return value


def normalise_doi(raw: str | None) -> str | None:
    """Return the canonical lowercase form of a DOI, or None if unusable.

    Idempotent: ``normalise_doi(normalise_doi(x)) == normalise_doi(x)``.

    >>> normalise_doi("https://doi.org/10.1234/ABC")
    '10.1234/abc'
    >>> normalise_doi("doi: 10.1016/j.micpro.2020.103534.")
    '10.1016/j.micpro.2020.103534'
    >>> normalise_doi("Unavailable") is None
    True
    >>> normalise_doi("not-a-doi") is None
    True
    """
    if raw is None:
        return None

    value = raw.strip()
    if value.lower() in _MISSING_MARKERS:
        return None

    # The DOI suffix is case-insensitive per the DOI specification, so fold case
    # once up front. This also lets the prefix matching below be plain `in`
    # checks rather than case-insensitive regexes.
    value = value.lower()

    # Strip any URL form. Loop because `https://doi.org/doi:10.1/x` does occur in
    # scraped reference lists.
    changed = True
    while changed:
        changed = False
        for prefix in _URL_PREFIXES:
            if value.startswith(prefix):
                value = value[len(prefix):]
                changed = True
                break
        stripped = _DOI_SCHEME_RE.sub("", value, count=1)
        if stripped != value:
            value = stripped
            changed = True

    value = value.strip()
    value = value.rstrip(_TRAILING_PUNCTUATION)
    value = _strip_balanced_trailing_brackets(value)
    value = value.rstrip(_TRAILING_PUNCTUATION).strip()

    # Re-check the missing markers: `doi:unavailable` reduces to `unavailable`
    # only after the prefix strip above.
    if value in _MISSING_MARKERS:
        return None

    if not _DOI_SHAPE_RE.match(value):
        return None

    return value


def is_valid_doi(raw: str | None) -> bool:
    """True when `raw` normalises to a usable DOI."""
    return normalise_doi(raw) is not None


# The DOI pattern from docs/06 §3.1. Distinct from _DOI_SHAPE_RE above, which is
# anchored because `normalise_doi` receives something already MEANT to be a DOI.
# This one scans PROSE for an embedded DOI, so it is unanchored.
#
# The suffix character class deliberately excludes whitespace but includes the
# punctuation DOIs legitimately contain — which is also why trailing sentence
# punctuation has to be stripped afterwards rather than excluded here: a DOI may
# genuinely end in a full stop, and the regex cannot tell that apart from the end
# of a sentence. docs/06 §3.3 names this as the trap that "causes a surprising
# share of failed lookups".
_DOI_IN_TEXT_RE = re.compile(
    r"10\.\d{4,9}/[-._;()/:a-zA-Z0-9<>\[\]]+",
    re.IGNORECASE,
)


def extract_dois(text: str | None) -> list[str]:
    """Find every DOI embedded in a block of text, normalised and deduplicated.

    Stage 2 of the matching cascade's first step (docs/06 §3.1): pull the DOI
    out of a raw reference string so the reference can be resolved exactly, at
    zero credit cost.

    >>> extract_dois("Kumar R. A study. J Biol. 2019. doi:10.1234/jab.2019.1122.")
    ['10.1234/jab.2019.1122']
    >>> extract_dois("See https://doi.org/10.1038/nature04227 and 10.1002/JSC.2630")
    ['10.1038/nature04227', '10.1002/jsc.2630']
    >>> extract_dois("No identifier here")
    []
    """
    if not text:
        return []

    found: list[str] = []
    for candidate in _DOI_IN_TEXT_RE.findall(text):
        # Reuse normalise_doi rather than reimplementing the cleanup, so there
        # is exactly one definition of what a canonical DOI looks like.
        normalised = normalise_doi(candidate)
        if normalised and normalised not in found:
            found.append(normalised)
    return found


def first_doi(text: str | None) -> str | None:
    """The first DOI in a block of text, or None.

    When a reference carries several, the first is the one being cited. A
    later one is usually the RETRACTION NOTICE's DOI — docs/06 §3.3 lists that
    as a trap, because resolving the notice instead of the paper produces a
    confident match to the wrong work.
    """
    found = extract_dois(text)
    return found[0] if found else None


# ---------------------------------------------------------------------------
# Non-DOI scholarly identifiers (arXiv, PMID, PMCID)
# ---------------------------------------------------------------------------

# Matches:
# - `arXiv:2407.13278`, `arXiv: 2407.13278v2`, `arXiv:hep-th/9901001`
# - `https://arxiv.org/abs/2407.13278`, `https://arxiv.org/pdf/2407.13278.pdf`
_ARXIV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:arxiv\s*:\s*|arxiv\.org/(?:abs|pdf)/)"
        r"((?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[a-z\-]+)?/\d{7})(?:v\d+)?)"
        r"(?:\.pdf)?",
        re.IGNORECASE,
    ),
)

_PMID_RE = re.compile(
    r"(?:\bPMID\s*:?\s*|pubmed\.ncbi\.nlm\.nih\.gov/)(\d{5,9})\b",
    re.IGNORECASE,
)

_PMCID_RE = re.compile(
    r"(?:\bPMCID\s*:?\s*|\b)(PMC\d{5,9})\b",
    re.IGNORECASE,
)


def extract_arxiv_ids(text: str | None) -> list[str]:
    """Return normalised arXiv identifiers (lowercase, without .pdf) in text order."""
    if not text:
        return []
    found: list[str] = []
    for pat in _ARXIV_PATTERNS:
        for match in pat.findall(text):
            norm = match.strip().lower()
            if norm and norm not in found:
                found.append(norm)
    return found


def first_arxiv(text: str | None) -> str | None:
    """Return the first arXiv identifier in text, or None."""
    found = extract_arxiv_ids(text)
    return found[0] if found else None


def arxiv_to_doi(arxiv_id: str | None) -> str | None:
    """Convert an arXiv ID (e.g. '2407.13278v2') to its canonical DataCite DOI.

    arXiv registers DOIs under prefix 10.48550/arXiv.<base_id> (without the
    version suffix).
    """
    if not arxiv_id:
        return None
    base = re.sub(r"v\d+$", "", arxiv_id.strip().lower())
    if not base:
        return None
    return normalise_doi(f"10.48550/arxiv.{base}")


def first_pmid(text: str | None) -> str | None:
    """Return the first PubMed ID (digits only) in text, or None."""
    if not text:
        return None
    m = _PMID_RE.search(text)
    return m.group(1) if m else None


def first_pmcid(text: str | None) -> str | None:
    """Return the first PubMed Central ID (e.g. 'PMC1234567') in text, or None."""
    if not text:
        return None
    m = _PMCID_RE.search(text)
    return m.group(1).upper() if m else None


def extract_identifiers(text: str | None) -> dict[str, str | None]:
    """Extract all supported academic identifiers from a reference string."""
    return {
        "doi": first_doi(text),
        "arxiv": first_arxiv(text),
        "pmid": first_pmid(text),
        "pmcid": first_pmcid(text),
    }
