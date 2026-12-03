"""Presentation metadata for the seven verdict states.

Colour, icon and label live together here because docs/08 §2 makes one rule
non-negotiable: **never signal a verdict with colour alone.** Every chip carries
icon + text + colour. Around 8% of men have some colour-vision deficiency, and a
red/green-only design fails them at exactly the moment the information matters
most.

Copy follows docs/08 §9: say what the data says. "This venue is not listed in
UGC-CARE", never "predatory journal" — an accusation we may not be able to
support, and one DECISIONS.md G1 forbids us from making in our own voice.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.integrity.scoring import (
    CHAIN_RISK,
    CLEAN,
    CONCERN,
    NOT_APPLICABLE,
    RETRACTED,
    SEVERITY_ORDER,
    UNVERIFIABLE,
    VENUE_FLAG,
)


@dataclass(frozen=True)
class VerdictPresentation:
    key: str
    label: str          # shown inside the chip
    icon: str           # carried alongside the label, never instead of it
    headline: str       # the card heading
    description: str    # the legend explanation


VERDICTS: dict[str, VerdictPresentation] = {
    RETRACTED: VerdictPresentation(
        key=RETRACTED,
        label="Retracted",
        icon="✕",            # ✕
        headline="Retracted — do not cite",
        description=(
            "A retraction notice exists for this paper in at least one "
            "authoritative source. We name which sources agreed."
        ),
    ),
    CONCERN: VerdictPresentation(
        key=CONCERN,
        label="Concern",
        icon="!",
        headline="Under concern — verify before citing",
        description=(
            "An expression of concern has been published, or the paper was "
            "retracted and later reinstated. Not the same as a retraction."
        ),
    ),
    VENUE_FLAG: VerdictPresentation(
        key=VENUE_FLAG,
        label="Venue",
        icon="⚑",            # ⚑
        headline="Venue credibility concern",
        description=(
            "The paper itself is not retracted, but its venue is not listed in "
            "UGC-CARE or DOAJ. That is a listing fact, not a judgement about the "
            "venue."
        ),
    ),
    CHAIN_RISK: VerdictPresentation(
        key=CHAIN_RISK,
        label="Chain",
        # U+26D3 CHAINS, which is what docs/08 §2 specifies. An earlier attempt
        # used U+26AD (marriage symbol, two linked rings) and it fell back to a
        # dot — no font coverage. The chip's TEXT carries the meaning regardless,
        # which is why "never colour alone" means icon AND text rather than
        # icon alone.
        icon="⛓",            # ⛓
        headline="Cites retracted work",
        description=(
            "This paper is not retracted, but its own bibliography contains "
            "retracted work. We show how many, and at what depth."
        ),
    ),
    CLEAN: VerdictPresentation(
        key=CLEAN,
        label="Clean",
        icon="✓",            # ✓
        headline="No issues found",
        description=(
            "No retraction or concern notices found under configured verification rules. "
            "Confirms direct retraction check on the paper itself; does not imply its entire bibliography was examined."
        ),
    ),
    UNVERIFIABLE: VerdictPresentation(
        key=UNVERIFIABLE,
        label="Could not verify",
        icon="?",
        headline="Could not verify — manual check needed",
        description=(
            "We could not confidently match this reference to a known paper. "
            "This does NOT mean it is retracted or invalid — it means we could "
            "not check it."
        ),
    ),
    NOT_APPLICABLE: VerdictPresentation(
        key=NOT_APPLICABLE,
        label="Not applicable",
        icon="—",            # —
        headline="Retraction check: Not applicable",
        description=(
            "Books, standards, datasets and web pages are not retracted in the "
            "way journal articles are, so they are not scored on that axis."
        ),
    ),
}


def legend() -> list[VerdictPresentation]:
    """The verdicts in severity order, for the landing page legend.

    Severity order (DECISIONS.md A2b) rather than alphabetical, because the
    ordering is itself the point: UNVERIFIABLE outranks CLEAN, so a reader
        scanning the list meets "could not verify" before "no issues found".
    """
    return [VERDICTS[key] for key in SEVERITY_ORDER if key in VERDICTS]


def presentation(verdict: str) -> VerdictPresentation:
    """Look up a verdict's presentation, falling back to UNVERIFIABLE.

    The fallback is UNVERIFIABLE and never CLEAN. An unknown verdict reaching
    the template is a bug, and the safe rendering of a bug is "we could not
    verify this" — not a green tick (docs/16 rule 7).
    """
    return VERDICTS.get(verdict, VERDICTS[UNVERIFIABLE])
