"""Tests for app/integrity/scoring.py — DECISIONS.md A5b and A5c.

Every expected number here was computed by hand from the formula, not read off a
run. The formula is `score = min(100, max_penalty + bonus)` where
`bonus = 0 if escalating <= 1 else min(55, 5 * (escalating - 1))` and `escalating`
counts only RETRACTED / CONCERN / VENUE_FLAG / CHAIN_RISK.

The most important tests in this file are in TestUnverifiableNeverEscalates and
TestRejectedFormulaRegressionGuards. They encode the reason this formula was
chosen over the three alternatives, so that a future "simplification" cannot
quietly reintroduce a rejected one.
"""

from __future__ import annotations

import pytest

from app.integrity.scoring import (
    ALL_VERDICTS,
    BONUS_CAP,
    BONUS_PER_EXTRA,
    MATCH_CONFIDENCE_THRESHOLD,
    gate_verdict_on_match,
    CHAIN_RISK,
    CLEAN,
    CONCERN,
    CRITICAL,
    ESCALATING_VERDICTS,
    HIGH,
    LOW,
    MODERATE,
    NOT_APPLICABLE,
    RETRACTED,
    SEVERITY_ORDER,
    UNVERIFIABLE,
    VENUE_FLAG,
    VERDICT_PENALTY,
    UnknownVerdictError,
    escalating_bonus,
    primary_verdict,
    reference_penalty,
    risk_band,
    score_report,
)


# ===========================================================================
# Constants match DECISIONS.md
# ===========================================================================

class TestConstants:
    def test_seven_verdict_states_exist(self):
        """DECISIONS.md A2: seven states, not the six in docs/05 §4's sketch."""
        assert len(ALL_VERDICTS) == 7

    def test_penalties_match_decisions_a5b(self):
        assert VERDICT_PENALTY == {
            RETRACTED: 45,
            CONCERN: 20,
            VENUE_FLAG: 15,
            CHAIN_RISK: 15,
            UNVERIFIABLE: 5,
            NOT_APPLICABLE: 0,
            CLEAN: 0,
        }

    def test_escalating_set_excludes_unverifiable_and_not_applicable(self):
        """THE design decision. RETRACTED is a claim about the paper;
        UNVERIFIABLE is a statement about our data coverage."""
        assert ESCALATING_VERDICTS == {RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK}
        assert UNVERIFIABLE not in ESCALATING_VERDICTS
        assert NOT_APPLICABLE not in ESCALATING_VERDICTS
        assert CLEAN not in ESCALATING_VERDICTS

    def test_bonus_cap_allows_the_scale_to_reach_100(self):
        """45 (worst penalty) + 55 (cap) = exactly 100, so a sufficiently bad
        bibliography can actually reach the top of the scale."""
        assert VERDICT_PENALTY[RETRACTED] + BONUS_CAP == 100

    def test_unverifiable_outranks_clean_in_severity_order(self):
        """DECISIONS.md A2b. A reference we could not verify is NEVER reported as
        clean, in any code path, under any circumstances."""
        assert SEVERITY_ORDER.index(UNVERIFIABLE) < SEVERITY_ORDER.index(CLEAN)

    def test_severity_order_covers_every_verdict(self):
        assert set(SEVERITY_ORDER) == ALL_VERDICTS


# ===========================================================================
# The worked examples from the decision analysis
# ===========================================================================

class TestWorkedExamples:
    """The exact table used to make the A5c decision. Hand-computed."""

    def test_50_refs_1_retracted(self):
        verdicts = [RETRACTED] + [CLEAN] * 49
        result = score_report(verdicts)
        assert (result.max_penalty, result.bonus, result.score) == (45, 0, 45)
        assert result.band == HIGH

    def test_50_refs_5_retracted(self):
        verdicts = [RETRACTED] * 5 + [CLEAN] * 45
        result = score_report(verdicts)
        # bonus = min(55, 5 * 4) = 20
        assert (result.max_penalty, result.bonus, result.score) == (45, 20, 65)
        assert result.band == HIGH

    def test_50_refs_12_retracted_reaches_critical(self):
        verdicts = [RETRACTED] * 12 + [CLEAN] * 38
        result = score_report(verdicts)
        # bonus = min(55, 5 * 11) = min(55, 55) = 55
        assert (result.max_penalty, result.bonus, result.score) == (45, 55, 100)
        assert result.band == CRITICAL

    def test_300_refs_60_unverifiable_rest_clean_stays_low(self):
        """THE case that decided the formula.

        Under a capped-sum rule this scores 300 -> capped 100 -> CRITICAL: a
        false alarm on a bibliography with nothing wrong with it. The measured
        no-DOI rate alone is 8.17% (data-inspection.md §3), so a 20% unverifiable
        rate on a long reference list is entirely normal.
        """
        verdicts = [UNVERIFIABLE] * 60 + [CLEAN] * 240
        result = score_report(verdicts)
        assert result.max_penalty == 5
        assert result.escalating_count == 0
        assert result.bonus == 0
        assert result.score == 5
        assert result.band == LOW

    def test_20_refs_1_concern(self):
        verdicts = [CONCERN] + [CLEAN] * 19
        result = score_report(verdicts)
        assert (result.max_penalty, result.bonus, result.score) == (20, 0, 20)
        assert result.band == MODERATE

    def test_10_refs_3_venue_flags(self):
        verdicts = [VENUE_FLAG] * 3 + [CLEAN] * 7
        result = score_report(verdicts)
        # bonus = min(55, 5 * 2) = 10
        assert (result.max_penalty, result.bonus, result.score) == (15, 10, 25)
        assert result.band == MODERATE


# ===========================================================================
# The key property: UNVERIFIABLE never escalates
# ===========================================================================

class TestUnverifiableNeverEscalates:
    @pytest.mark.parametrize("count", [1, 10, 60, 300, 1000])
    def test_any_number_of_unverifiable_scores_exactly_5(self, count):
        """However many references we could not check, the score stays at the
        single-UNVERIFIABLE penalty. Our coverage gap is not the paper's fault."""
        result = score_report([UNVERIFIABLE] * count)
        assert result.score == 5
        assert result.band == LOW
        assert result.bonus == 0

    @pytest.mark.parametrize("count", [1, 50, 500])
    def test_any_number_of_not_applicable_scores_zero(self, count):
        """Books, standards and guidelines are not retractable. 586 Book Chapter
        and 141 Guideline rows exist in the real corpus (data-inspection §5)."""
        result = score_report([NOT_APPLICABLE] * count)
        assert result.score == 0
        assert result.band == LOW

    def test_unverifiable_does_not_inflate_a_real_problem(self):
        """1 retracted + 200 unverifiable scores the same as 1 retracted alone.
        The retraction sets the band; the coverage gap adds nothing."""
        alone = score_report([RETRACTED])
        with_gaps = score_report([RETRACTED] + [UNVERIFIABLE] * 200)
        assert alone.score == with_gaps.score == 45
        assert with_gaps.escalating_count == 1

    def test_mixed_non_escalating_verdicts_do_not_accumulate(self):
        verdicts = [UNVERIFIABLE] * 100 + [NOT_APPLICABLE] * 100 + [CLEAN] * 100
        result = score_report(verdicts)
        assert result.escalating_count == 0
        assert result.score == 5
        assert result.band == LOW


# ===========================================================================
# Regression guards against the three rejected formulas
# ===========================================================================

class TestRejectedFormulaRegressionGuards:
    """If someone ever "simplifies" the formula into one of the rejected
    alternatives, these tests fail. Each names the formula it guards against.
    """

    def test_not_capped_sum(self):
        """Capped sum would give 100/CRITICAL here. We give 5/LOW."""
        result = score_report([UNVERIFIABLE] * 60 + [CLEAN] * 240)
        assert result.score == 5, (
            "score looks like a capped SUM — UNVERIFIABLE must not accumulate"
        )

    def test_not_capped_sum_on_escalating_verdicts_either(self):
        """3 retracted: capped sum gives 135 -> 100. We give 45 + 10 = 55."""
        result = score_report([RETRACTED] * 3)
        assert result.score == 55, "score looks like a capped SUM"

    def test_not_weighted_average(self):
        """Weighted average would dilute 1 retracted in 300 refs to ~0.15/LOW.
        A single retraction must still reach HIGH."""
        result = score_report([RETRACTED] + [CLEAN] * 299)
        assert result.score == 45
        assert result.band == HIGH, (
            "score looks like a weighted AVERAGE — one retraction got diluted"
        )

    def test_not_plain_max(self):
        """Plain max is insensitive to quantity: 1 and 12 retracted both score 45.
        Quantity must move the score."""
        one = score_report([RETRACTED])
        twelve = score_report([RETRACTED] * 12)
        assert twelve.score > one.score, (
            "score looks like a plain MAX — quantity is being ignored"
        )
        assert twelve.band == CRITICAL and one.band == HIGH

    def test_long_clean_bibliography_is_not_penalised_for_length(self):
        """Capped sum penalises length structurally: a review article with 200
        references would score higher than a short paper for no reason."""
        short = score_report([CLEAN] * 10)
        long = score_report([CLEAN] * 300)
        assert short.score == long.score == 0


# ===========================================================================
# The bonus function
# ===========================================================================

class TestEscalatingBonus:
    @pytest.mark.parametrize(
        "count,expected",
        [
            (0, 0),
            (1, 0),      # a single problem scores its own penalty, no bonus
            (2, 5),
            (3, 10),
            (5, 20),
            (6, 25),
            (12, 55),    # 5 * 11 = 55, exactly at the cap
            (13, 55),    # capped
            (100, 55),   # still capped
        ],
    )
    def test_bonus_curve(self, count, expected):
        assert escalating_bonus(count) == expected

    def test_bonus_never_exceeds_the_cap(self):
        assert all(escalating_bonus(n) <= BONUS_CAP for n in range(0, 500))

    def test_bonus_is_monotonic_non_decreasing(self):
        values = [escalating_bonus(n) for n in range(0, 100)]
        assert all(b >= a for a, b in zip(values, values[1:]))

    def test_increment_matches_the_constant(self):
        assert escalating_bonus(3) - escalating_bonus(2) == BONUS_PER_EXTRA


# ===========================================================================
# Bands
# ===========================================================================

class TestRiskBand:
    @pytest.mark.parametrize(
        "score,expected",
        [
            (0, LOW), (1, LOW), (15, LOW),
            (16, MODERATE), (25, MODERATE), (40, MODERATE),
            (41, HIGH), (55, HIGH), (70, HIGH),
            (71, CRITICAL), (90, CRITICAL), (100, CRITICAL),
        ],
    )
    def test_band_boundaries(self, score, expected):
        """DECISIONS.md A5b: 0-15 Low, 16-40 Moderate, 41-70 High, 71-100 Critical."""
        assert risk_band(score) == expected

    @pytest.mark.parametrize("bad", [-1, 101, 1000, -100])
    def test_out_of_range_score_is_rejected(self, bad):
        with pytest.raises(ValueError, match="score must be"):
            risk_band(bad)


# ===========================================================================
# Per-reference penalty and primary verdict
# ===========================================================================

class TestReferencePenalty:
    @pytest.mark.parametrize("verdict,expected", sorted(VERDICT_PENALTY.items()))
    def test_each_verdict_returns_its_penalty(self, verdict, expected):
        assert reference_penalty(verdict) == expected

    @pytest.mark.parametrize(
        "bad", ["retracted", "WITHDRAWN", "", "clean", "RETRACTED ", "OK"]
    )
    def test_unknown_verdict_raises_rather_than_defaulting(self, bad):
        """A silent default of 0 would be the no-false-clean rule failing quietly
        — the single most damaging thing this product could do."""
        with pytest.raises(UnknownVerdictError):
            reference_penalty(bad)


class TestPrimaryVerdict:
    def test_retracted_wins_over_everything(self):
        assert primary_verdict([CLEAN, CHAIN_RISK, RETRACTED, CONCERN]) == RETRACTED

    def test_unverifiable_beats_clean(self):
        """DECISIONS.md A2b — the ethical spine of the product."""
        assert primary_verdict([CLEAN, UNVERIFIABLE]) == UNVERIFIABLE

    def test_not_applicable_beats_clean(self):
        assert primary_verdict([CLEAN, NOT_APPLICABLE]) == NOT_APPLICABLE

    def test_unverifiable_beats_not_applicable(self):
        assert primary_verdict([NOT_APPLICABLE, UNVERIFIABLE]) == UNVERIFIABLE

    @pytest.mark.parametrize(
        "verdicts,expected",
        [
            ([CONCERN, VENUE_FLAG], CONCERN),
            ([VENUE_FLAG, CHAIN_RISK], VENUE_FLAG),
            ([CHAIN_RISK, UNVERIFIABLE], CHAIN_RISK),
            ([CLEAN], CLEAN),
        ],
    )
    def test_severity_ordering(self, verdicts, expected):
        assert primary_verdict(verdicts) == expected

    def test_empty_list_is_unverifiable_not_clean(self):
        """No verdicts means we learned nothing, which is UNVERIFIABLE. Defaulting
        to CLEAN here would be exactly the bug docs/16 rule 7 forbids."""
        assert primary_verdict([]) == UNVERIFIABLE

    def test_unknown_verdict_raises(self):
        with pytest.raises(UnknownVerdictError):
            primary_verdict([CLEAN, "MADE_UP"])


# ===========================================================================
# Edge cases and reported metadata
# ===========================================================================

class TestEdgeCases:
    def test_empty_report_scores_zero(self):
        result = score_report([])
        assert result.score == 0
        assert result.band == LOW
        assert result.reference_count == 0
        assert result.verdict_counts == {}

    def test_all_clean_scores_zero(self):
        result = score_report([CLEAN] * 40)
        assert result.score == 0
        assert result.band == LOW

    def test_score_is_never_above_100(self):
        result = score_report([RETRACTED] * 500)
        assert result.score == 100

    def test_score_is_never_negative(self):
        for verdict in ALL_VERDICTS:
            assert score_report([verdict]).score >= 0

    def test_unknown_verdict_in_report_raises(self):
        with pytest.raises(UnknownVerdictError, match="MADE_UP"):
            score_report([CLEAN, "MADE_UP", RETRACTED])

    def test_verdict_counts_are_reported(self):
        result = score_report([RETRACTED, RETRACTED, CLEAN, UNVERIFIABLE])
        assert result.verdict_counts == {RETRACTED: 2, CLEAN: 1, UNVERIFIABLE: 1}
        assert result.reference_count == 4

    def test_is_escalated_flag(self):
        assert score_report([RETRACTED]).is_escalated is False
        assert score_report([RETRACTED, RETRACTED]).is_escalated is True
        assert score_report([UNVERIFIABLE] * 50).is_escalated is False


class TestMatchGate:
    """gate_verdict_on_match — the mirror image of the no-false-clean rule.

    docs/16 rule 7 forbids defaulting to CLEAN when unsure. This forbids
    defaulting to a FINDING when unsure. Both reduce to: an unidentified
    reference gets UNVERIFIABLE, in either direction.

    FOUND BY A REAL BUG. The demo seeder raised a verdict wherever the retraction
    waterfall returned something more severe than the stored one, and promoted a
    0.610-confidence reference from UNVERIFIABLE to CONCERN — asserting an
    expression of concern about a paper it had not identified.
    """

    def test_threshold_matches_decisions_m1(self):
        assert MATCH_CONFIDENCE_THRESHOLD == 0.820

    @pytest.mark.parametrize(
        "verdict",
        [RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK, CLEAN],
    )
    def test_null_confidence_forces_unverifiable(self, verdict):
        """No confidence means no identification, so no verdict about the paper."""
        assert gate_verdict_on_match(verdict, None) == UNVERIFIABLE

    @pytest.mark.parametrize("confidence", [0.0, 0.5, 0.610, 0.819])
    @pytest.mark.parametrize("verdict", [RETRACTED, CONCERN, CLEAN])
    def test_below_threshold_forces_unverifiable(self, verdict, confidence):
        assert gate_verdict_on_match(verdict, confidence) == UNVERIFIABLE

    def test_the_exact_bug_case(self):
        """0.610 confidence + a Reinstatement in the mirror must NOT read CONCERN."""
        assert gate_verdict_on_match(CONCERN, 0.610) == UNVERIFIABLE

    @pytest.mark.parametrize("confidence", [0.820, 0.9, 1.0])
    @pytest.mark.parametrize(
        "verdict", [RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK, CLEAN]
    )
    def test_at_or_above_threshold_the_verdict_stands(self, verdict, confidence):
        """0.820 is the inclusive boundary."""
        assert gate_verdict_on_match(verdict, confidence) == verdict

    def test_not_applicable_survives_a_missing_confidence(self):
        """Reference TYPE is knowable from the reference text itself, without
        resolving which paper it is: "Smith, A Handbook of X, 3rd ed." is a book
        whether or not we matched it."""
        assert gate_verdict_on_match(NOT_APPLICABLE, None) == NOT_APPLICABLE
        assert gate_verdict_on_match(NOT_APPLICABLE, 0.2) == NOT_APPLICABLE

    def test_unverifiable_stays_unverifiable(self):
        assert gate_verdict_on_match(UNVERIFIABLE, None) == UNVERIFIABLE
        assert gate_verdict_on_match(UNVERIFIABLE, 0.99) == UNVERIFIABLE

    @pytest.mark.parametrize("junk", ["abc", "", object()])
    def test_unparseable_confidence_fails_closed(self, junk):
        """A confidence we cannot read is a confidence we do not have."""
        assert gate_verdict_on_match(CLEAN, junk) == UNVERIFIABLE

    def test_gate_is_applied_before_severity_comparison(self):
        """The ordering that the bug got wrong: gate FIRST, then compare.

        Gating after comparing lets a more-severe-but-ungated verdict win, which
        is exactly how a 0.610 match became CONCERN.
        """
        from app.integrity.scoring import SEVERITY_ORDER

        severity = {v: i for i, v in enumerate(SEVERITY_ORDER)}
        stored, waterfall_said, confidence = UNVERIFIABLE, CONCERN, 0.610

        # Wrong order: compare first.
        naive = (waterfall_said
                 if severity[waterfall_said] < severity[stored] else stored)
        assert naive == CONCERN, "demonstrating the bug"

        # Right order: gate first.
        gated = gate_verdict_on_match(waterfall_said, confidence)
        correct = gated if severity[gated] < severity[stored] else stored
        assert correct == UNVERIFIABLE


class TestMixedRealisticReports:
    def test_mostly_clean_with_one_chain_risk(self):
        verdicts = [CHAIN_RISK] + [CLEAN] * 29 + [UNVERIFIABLE] * 5
        result = score_report(verdicts)
        assert result.max_penalty == 15
        assert result.escalating_count == 1
        assert result.score == 15
        assert result.band == LOW

    def test_one_retracted_several_venue_flags_and_gaps(self):
        verdicts = (
            [RETRACTED]
            + [VENUE_FLAG] * 3
            + [UNVERIFIABLE] * 12
            + [CLEAN] * 34
        )
        result = score_report(verdicts)
        # escalating = 1 retracted + 3 venue = 4 -> bonus = min(55, 5*3) = 15
        assert result.escalating_count == 4
        assert result.bonus == 15
        assert result.score == 60
        assert result.band == HIGH

    def test_concerns_only_escalate_within_their_band(self):
        result = score_report([CONCERN] * 4 + [CLEAN] * 20)
        # 20 + min(55, 5*3) = 20 + 15 = 35
        assert result.score == 35
        assert result.band == MODERATE
