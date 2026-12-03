"""Risk scoring — per-reference penalties and the report-level rollup.

Implements DECISIONS.md A5b (penalties, bands) and A5c (how penalties combine).

THE CENTRAL DESIGN PRINCIPLE, and the thing to be able to say in a viva:

    RETRACTED is a factual claim about the paper.
    UNVERIFIABLE is a statement about OUR OWN data coverage.
    They must not feed the same accumulator, because one is the paper's problem
    and the other is ours.

That distinction is why `UNVERIFIABLE` and `NOT_APPLICABLE` carry a penalty but do
NOT escalate the score. Without it, a clean 300-reference bibliography with a
perfectly normal unverifiable rate would score Critical — a false alarm on a paper
where nothing is wrong, and a direct violation of docs/00's non-negotiable #1.

Three alternatives were considered and rejected (DECISIONS.md A5c records why):

  capped sum       — 300 refs, nothing wrong, 60 unverifiable -> 100/Critical.
                     Also penalises long bibliographies structurally: a review
                     article is mechanically more likely to score high than a
                     short paper, which measures length rather than integrity.
  weighted average — 1 retracted in 300 refs dilutes to ~0.15/Low, understating
                     a genuine problem.
  plain max        — insensitive to quantity: 1 and 12 retracted both score 45.
"""

from __future__ import annotations

from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Verdict vocabulary — the 7 states from DECISIONS.md A2
# ---------------------------------------------------------------------------

RETRACTED = "RETRACTED"
CONCERN = "CONCERN"
VENUE_FLAG = "VENUE_FLAG"
CHAIN_RISK = "CHAIN_RISK"
CLEAN = "CLEAN"
UNVERIFIABLE = "UNVERIFIABLE"
NOT_APPLICABLE = "NOT_APPLICABLE"

ALL_VERDICTS: frozenset[str] = frozenset({
    RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK,
    CLEAN, UNVERIFIABLE, NOT_APPLICABLE,
})

# Severity order for picking a reference's PRIMARY verdict when several apply
# (DECISIONS.md A2b). UNVERIFIABLE deliberately outranks CLEAN: when we could not
# verify something, that fact must win over a default of "looks fine".
SEVERITY_ORDER: tuple[str, ...] = (
    RETRACTED,
    CONCERN,
    VENUE_FLAG,
    CHAIN_RISK,
    UNVERIFIABLE,
    NOT_APPLICABLE,
    CLEAN,
)

# ---------------------------------------------------------------------------
# Penalties and bands — DECISIONS.md A5b
# ---------------------------------------------------------------------------

VERDICT_PENALTY: dict[str, int] = {
    RETRACTED: 45,
    CONCERN: 20,
    VENUE_FLAG: 15,
    CHAIN_RISK: 15,
    UNVERIFIABLE: 5,
    NOT_APPLICABLE: 0,
    CLEAN: 0,
}

# Verdicts that ESCALATE the report score when several references carry them.
# Deliberately excludes UNVERIFIABLE and NOT_APPLICABLE — see the module docstring.
ESCALATING_VERDICTS: frozenset[str] = frozenset({
    RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK,
})

# Bonus parameters — DECISIONS.md A5c.
# BONUS_PER_EXTRA x (escalating - 1), capped at BONUS_CAP.
# The cap is 55 so that max_penalty (45 for RETRACTED) + 55 reaches exactly 100,
# meaning a sufficiently bad bibliography can actually reach the top of the scale.
BONUS_PER_EXTRA: int = 5
BONUS_CAP: int = 55

MAX_SCORE: int = 100

# Band thresholds — DECISIONS.md A5b. Upper bound of each band, inclusive.
BAND_LOW_MAX: int = 15
BAND_MODERATE_MAX: int = 40
BAND_HIGH_MAX: int = 70

LOW = "LOW"
MODERATE = "MODERATE"
HIGH = "HIGH"
CRITICAL = "CRITICAL"


# DECISIONS.md M1. Also written into trg_before_insert_report_item, so the
# database enforces the same floor independently of this module.
MATCH_CONFIDENCE_THRESHOLD = 0.820
AMBIGUOUS_CONFIDENCE_FLOOR = 0.550

# Explicit publication identity outcomes (kept separate from retraction status)
IDENTITY_CONFIRMED = "IDENTITY_CONFIRMED"
IDENTITY_AMBIGUOUS = "IDENTITY_AMBIGUOUS"
IDENTITY_UNCONFIRMED = "IDENTITY_UNCONFIRMED"
IDENTITY_DATA_UNAVAILABLE = "DATA_UNAVAILABLE"


def classify_identity_status(
    *,
    paper_id: int | None,
    match_confidence: float | None,
    identity_confirmed: bool,
    degraded: bool = False,
    is_conflict: bool = False,
) -> str:
    """Classify publication identity outcome using configurable thresholds."""
    if identity_confirmed:
        return IDENTITY_CONFIRMED
    if degraded and paper_id is None:
        return IDENTITY_DATA_UNAVAILABLE
    if is_conflict:
        return IDENTITY_AMBIGUOUS
    if paper_id is not None and match_confidence is not None:
        try:
            if float(match_confidence) >= AMBIGUOUS_CONFIDENCE_FLOOR:
                return IDENTITY_AMBIGUOUS
        except (TypeError, ValueError):
            pass
    return IDENTITY_UNCONFIRMED


def gate_verdict_on_match(verdict: str, match_confidence: float | None) -> str:
    """Force UNVERIFIABLE when the reference was not confidently matched.

    THE MATCH GATE COMES FIRST, ALWAYS. Below the M1 threshold we do not know
    WHICH paper a reference refers to, so any verdict derived from the paper we
    tentatively matched is a claim about a different work. Reporting
    "expression of concern" for a reference matched at 0.61 confidence asserts
    something about a paper the user may not have cited at all.

    This is the mirror image of the rule in docs/16 rule 7. That rule forbids
    defaulting to CLEAN when we are unsure; this one forbids defaulting to a
    FINDING when we are unsure. Both reduce to: an unidentified reference gets
    UNVERIFIABLE, in either direction.

    Found by a real bug. The demo seeder raised verdicts wherever the retraction
    waterfall returned something more severe than the stored verdict, and
    cheerfully promoted a 0.610-confidence reference from UNVERIFIABLE to
    CONCERN — a finding about a paper it had not identified.
    """
    if verdict == NOT_APPLICABLE:
        # Reference TYPE is knowable from the reference text itself, without
        # resolving which paper it is: "Smith, A Handbook of X, 3rd ed." is a
        # book whether or not we matched it.
        return verdict
    if match_confidence is None:
        return UNVERIFIABLE
    try:
        if float(match_confidence) < MATCH_CONFIDENCE_THRESHOLD:
            return UNVERIFIABLE
    except (TypeError, ValueError):
        return UNVERIFIABLE
    return verdict


class UnknownVerdictError(ValueError):
    """Raised when a verdict outside the 7-state model is scored.

    Deliberately an error rather than a default. A silent fallback would let a
    typo or a new verdict score as 0, which is the no-false-clean rule failing
    quietly — the single most damaging thing this product could do.
    """


@dataclass(frozen=True)
class ReportScore:
    """The result of scoring one report's references."""

    score: int
    band: str
    max_penalty: int
    escalating_count: int
    bonus: int
    reference_count: int
    verdict_counts: dict[str, int]

    @property
    def is_escalated(self) -> bool:
        """True when quantity pushed the score above the worst single reference."""
        return self.bonus > 0


# ---------------------------------------------------------------------------
# Per-reference scoring
# ---------------------------------------------------------------------------

def reference_penalty(verdict: str) -> int:
    """Penalty points for one reference's verdict (DECISIONS.md A5b)."""
    if verdict not in VERDICT_PENALTY:
        raise UnknownVerdictError(
            f"{verdict!r} is not one of the 7 verdict states; "
            f"expected one of {sorted(ALL_VERDICTS)}"
        )
    return VERDICT_PENALTY[verdict]


def primary_verdict(verdicts: list[str]) -> str:
    """Pick the single verdict to display when several apply to one reference.

    Uses SEVERITY_ORDER from DECISIONS.md A2b, in which UNVERIFIABLE outranks
    CLEAN. A reference we could not verify is never reported as clean, in any
    code path, under any circumstances.
    """
    if not verdicts:
        return UNVERIFIABLE

    unknown = set(verdicts) - ALL_VERDICTS
    if unknown:
        raise UnknownVerdictError(
            f"unknown verdict(s) {sorted(unknown)}; "
            f"expected a subset of {sorted(ALL_VERDICTS)}"
        )

    for candidate in SEVERITY_ORDER:
        if candidate in verdicts:
            return candidate
    return UNVERIFIABLE  # unreachable; SEVERITY_ORDER covers every verdict


# ---------------------------------------------------------------------------
# Report-level rollup — DECISIONS.md A5c
# ---------------------------------------------------------------------------

def escalating_bonus(escalating_count: int) -> int:
    """Bonus points contributed by having MORE THAN ONE escalating reference.

    Zero for 0 or 1, so a single problem scores exactly its own penalty and the
    band is set by severity alone. Beyond that, each additional escalating
    reference adds BONUS_PER_EXTRA, capped at BONUS_CAP.
    """
    if escalating_count <= 1:
        return 0
    return min(BONUS_CAP, BONUS_PER_EXTRA * (escalating_count - 1))


def risk_band(score: int) -> str:
    """Map a 0-100 score to its band (DECISIONS.md A5b)."""
    if score < 0 or score > MAX_SCORE:
        raise ValueError(f"score must be 0-{MAX_SCORE}; got {score}")
    if score <= BAND_LOW_MAX:
        return LOW
    if score <= BAND_MODERATE_MAX:
        return MODERATE
    if score <= BAND_HIGH_MAX:
        return HIGH
    return CRITICAL


def score_report(verdicts: list[str]) -> ReportScore:
    """Combine per-reference verdicts into one 0-100 report score.

    DECISIONS.md A5c: base max + escalating bonus.

        escalating = refs whose verdict is in ESCALATING_VERDICTS
        bonus      = 0 if escalating <= 1 else min(55, 5 * (escalating - 1))
        score      = min(100, max_penalty + bonus)

    Worked examples, all verifiable by hand:

        50 refs, 1 retracted            -> 45 + 0  = 45   HIGH
        50 refs, 5 retracted            -> 45 + 20 = 65   HIGH
        50 refs, 12 retracted           -> 45 + 55 = 100  CRITICAL
        300 refs, 60 unverifiable, rest clean
                                        ->  5 + 0  = 5    LOW   <- the key case
        20 refs, 1 concern              -> 20 + 0  = 20   MODERATE
        10 refs, 3 venue flags          -> 15 + 10 = 25   MODERATE

    The fourth line is why this formula was chosen. Under a capped-sum rule it
    would score 100/Critical on a bibliography with nothing wrong with it.
    """
    unknown = set(verdicts) - ALL_VERDICTS
    if unknown:
        raise UnknownVerdictError(
            f"unknown verdict(s) {sorted(unknown)}; "
            f"expected a subset of {sorted(ALL_VERDICTS)}"
        )

    counts: dict[str, int] = {}
    for verdict in verdicts:
        counts[verdict] = counts.get(verdict, 0) + 1

    max_penalty = max((VERDICT_PENALTY[v] for v in verdicts), default=0)
    escalating_count = sum(1 for v in verdicts if v in ESCALATING_VERDICTS)
    bonus = escalating_bonus(escalating_count)
    score = min(MAX_SCORE, max_penalty + bonus)

    return ReportScore(
        score=score,
        band=risk_band(score),
        max_penalty=max_penalty,
        escalating_count=escalating_count,
        bonus=bonus,
        reference_count=len(verdicts),
        verdict_counts=counts,
    )
