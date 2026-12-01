"""Tests for the retraction waterfall (docs/06 §2).

Mostly pure: resolution is a function over per-source answers, so the truth table
can be exercised exhaustively without a database or a network.

The tests that matter most:

  TestNeverFalseClean       — docs/00 non-negotiable #1, from every direction.
  TestReinstatementConflict — the documented deviation where docs/06 §2 STEP 1
                              contradicts docs/06 §2 RESOLUTION.
  TestDegradedOperation     — docs/03 §6: a degraded answer honestly labelled
                              beats a confident wrong one.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.clients.base import UpstreamUnavailable
from app.integrity.scoring import CLEAN, CONCERN, RETRACTED, UNVERIFIABLE
from app.integrity.waterfall import (
    SOURCE_CROSSREF,
    SOURCE_MIRROR,
    SOURCE_OPENALEX,
    RetractionWaterfall,
    SourceAnswer,
    interpret_crossref,
    interpret_mirror_notices,
    interpret_openalex,
    mirror_age_days,
    resolve,
)
from tests.fakes import FakeRedis, FakeResponse, FakeSession, openalex_work


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def mirror(nature: str | None, *, count: int = 1,
           when: date | None = None) -> SourceAnswer:
    if nature is None:
        return interpret_mirror_notices([])
    return interpret_mirror_notices([
        {"nature": nature, "retraction_date": when or date(2024, 1, 1),
         "notice_doi": "10.1234/notice", "reasons": "Paper Mill"}
    ] * count)


def upstream(source: str, *, found: bool | None, retracted: bool | None,
             concern: bool | None = None,
             error: str | None = None) -> SourceAnswer:
    return SourceAnswer(source=source, found=found, retracted=retracted,
                        concern=concern, error=error)


def answers(mirror_answer, openalex_answer, crossref_answer) -> dict:
    return {
        SOURCE_MIRROR: mirror_answer,
        SOURCE_OPENALEX: openalex_answer,
        SOURCE_CROSSREF: crossref_answer,
    }


# ===========================================================================
# Per-source interpretation
# ===========================================================================

class TestMirrorInterpretation:
    def test_no_notice_is_a_negative_not_an_absence(self):
        """The mirror holds all 72,399 RW notices, so "no row" IS a meaningful
        statement about the retraction corpus. It says nothing about whether the
        paper exists, which is why `found` is reported separately."""
        answer = interpret_mirror_notices([])
        assert answer.found is False
        assert answer.retracted is False
        assert answer.says_clean is False, (
            "an empty mirror must not positively assert the paper is clean"
        )

    @pytest.mark.parametrize(
        "nature,retracted,concern,reinstated",
        [
            ("Retraction", True, False, False),
            ("Expression of concern", False, True, False),
            ("Correction", False, False, False),
            ("Reinstatement", False, False, True),
        ],
    )
    def test_each_nature_maps_correctly(self, nature, retracted, concern,
                                        reinstated):
        answer = mirror(nature)
        assert answer.retracted is retracted
        assert answer.concern is concern
        assert answer.reinstated is reinstated

    def test_latest_notice_decides_current_status(self):
        """Notices arrive newest-first. The same rule as recompute_is_retracted
        and trg_after_insert_retraction — three implementations of one rule."""
        answer = interpret_mirror_notices([
            {"nature": "Reinstatement", "retraction_date": date(2024, 6, 1)},
            {"nature": "Retraction", "retraction_date": date(2023, 1, 1)},
        ])
        assert answer.reinstated is True
        assert answer.retracted is False

    def test_all_natures_are_preserved_for_the_audit_trail(self):
        answer = interpret_mirror_notices([
            {"nature": "Reinstatement", "retraction_date": date(2024, 6, 1)},
            {"nature": "Retraction", "retraction_date": date(2023, 1, 1)},
        ])
        assert answer.detail["all_natures"] == ["Reinstatement", "Retraction"]
        assert answer.detail["notice_count"] == 2


class TestOpenAlexInterpretation:
    def test_absent_record_does_not_assert_not_retracted(self):
        """A paper OpenAlex has never heard of tells us NOTHING about its
        retraction status. Reporting retracted=False would be fabrication."""
        answer = interpret_openalex(None)
        assert answer.found is False
        assert answer.retracted is None
        assert answer.says_clean is False

    def test_retracted_work(self):
        from app.clients.openalex import parse_work
        answer = interpret_openalex(parse_work(openalex_work(is_retracted=True)))
        assert answer.found is True
        assert answer.retracted is True

    def test_clean_work_positively_asserts_cleanliness(self):
        from app.clients.openalex import parse_work
        answer = interpret_openalex(parse_work(openalex_work(is_retracted=False)))
        assert answer.says_clean is True

    def test_title_prefix_is_recorded_but_does_not_drive_the_verdict(self):
        """OpenAlex prefixes retracted titles with "RETRACTED: " — a display
        convention, not a data field, so it is audit material only."""
        from app.clients.openalex import parse_work
        work = parse_work(openalex_work(
            title="RETRACTED: Something", is_retracted=False
        ))
        answer = interpret_openalex(work)
        assert answer.detail["title_prefix_signals_retraction"] is True
        assert answer.retracted is False


class TestCrossrefInterpretation:
    def test_not_found(self):
        answer = interpret_crossref(
            {"source": "crossref", "found": False, "retracted": None,
             "concern": None, "notices": []}
        )
        assert answer.found is False
        assert answer.retracted is None

    def test_retracted(self):
        answer = interpret_crossref(
            {"found": True, "retracted": True, "concern": False,
             "notices": [{"type": "retraction"}]}
        )
        assert answer.says_retracted is True


# ===========================================================================
# THE no-false-clean rule, from every direction
# ===========================================================================

class TestNeverFalseClean:
    def test_nothing_found_anywhere_is_unverifiable(self):
        """docs/06 §1 rule 2: CLEAN requires positive confirmation, not absence
        of evidence. A paper nobody has heard of is UNVERIFIABLE."""
        result = resolve(answers(
            mirror(None),
            upstream(SOURCE_OPENALEX, found=False, retracted=None),
            upstream(SOURCE_CROSSREF, found=False, retracted=None),
        ))
        assert result.verdict == UNVERIFIABLE
        assert result.found_anywhere is False

    def test_empty_mirror_alone_cannot_produce_clean(self):
        """"Not in the retraction database" is only meaningful if the paper IS in
        a bibliographic database (docs/06 §1 rule 2)."""
        result = resolve(answers(
            mirror(None),
            upstream(SOURCE_OPENALEX, found=False, retracted=None),
            upstream(SOURCE_CROSSREF, found=False, retracted=None),
        ))
        assert result.verdict != CLEAN

    def test_all_upstreams_erroring_does_not_produce_clean(self):
        """Two unreachable upstreams plus a quiet mirror is not evidence of
        cleanliness — it is evidence of nothing."""
        result = resolve(answers(
            mirror(None),
            upstream(SOURCE_OPENALEX, found=None, retracted=None, error="timeout"),
            upstream(SOURCE_CROSSREF, found=None, retracted=None, error="timeout"),
        ))
        assert result.verdict == UNVERIFIABLE
        assert result.is_degraded is True

    def test_clean_requires_a_positive_existence_confirmation(self):
        result = resolve(answers(
            mirror(None),
            upstream(SOURCE_OPENALEX, found=True, retracted=False),
            upstream(SOURCE_CROSSREF, found=False, retracted=None),
        ))
        assert result.verdict == CLEAN
        assert result.found_anywhere is True

    def test_no_usable_doi_is_unverifiable(self):
        waterfall = RetractionWaterfall()
        result = waterfall.check("not-a-doi")
        assert result.verdict == UNVERIFIABLE


# ===========================================================================
# Positive detection and fail-safe
# ===========================================================================

class TestPositiveDetection:
    @pytest.mark.parametrize("positive_source", [
        SOURCE_MIRROR, SOURCE_OPENALEX, SOURCE_CROSSREF,
    ])
    def test_any_single_source_positive_yields_retracted(self, positive_source):
        """docs/06 §2 RESOLUTION: any source positive -> RETRACTED."""
        built = answers(
            mirror("Retraction") if positive_source == SOURCE_MIRROR
            else mirror(None),
            upstream(SOURCE_OPENALEX, found=True,
                     retracted=(positive_source == SOURCE_OPENALEX)),
            upstream(SOURCE_CROSSREF, found=True,
                     retracted=(positive_source == SOURCE_CROSSREF)),
        )
        assert resolve(built).verdict == RETRACTED

    def test_all_three_agreeing_on_retracted(self):
        result = resolve(answers(
            mirror("Retraction"),
            upstream(SOURCE_OPENALEX, found=True, retracted=True),
            upstream(SOURCE_CROSSREF, found=True, retracted=True),
        ))
        assert result.verdict == RETRACTED
        assert result.disagreement is False

    def test_expression_of_concern_yields_concern_not_retracted(self):
        """CONCERN and RETRACTED are different claims. "Verify before citing" is
        not "do not cite"."""
        result = resolve(answers(
            mirror("Expression of concern"),
            upstream(SOURCE_OPENALEX, found=True, retracted=False),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        assert result.verdict == CONCERN

    def test_retraction_outranks_concern(self):
        result = resolve(answers(
            mirror("Expression of concern"),
            upstream(SOURCE_OPENALEX, found=True, retracted=True),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        assert result.verdict == RETRACTED

    def test_correction_alone_is_clean(self):
        """A correction is a normal part of the research process."""
        result = resolve(answers(
            mirror("Correction"),
            upstream(SOURCE_OPENALEX, found=True, retracted=False),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        assert result.verdict == CLEAN


class TestDisagreementFailsSafe:
    def test_mirror_positive_upstreams_negative_fails_safe(self):
        """RW indexes some retractions before the others
        (docs/06 §"Why run all three"). The mirror being ahead is the expected
        case, not an anomaly."""
        result = resolve(answers(
            mirror("Retraction"),
            upstream(SOURCE_OPENALEX, found=True, retracted=False),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        assert result.verdict == RETRACTED
        assert result.disagreement is True
        assert any("disagree" in n for n in result.notes)

    def test_crossref_positive_mirror_negative_fails_safe(self):
        """Publishers deposit some retractions to Crossref before RW picks them
        up — the lag runs in both directions."""
        result = resolve(answers(
            mirror(None),
            upstream(SOURCE_OPENALEX, found=True, retracted=False),
            upstream(SOURCE_CROSSREF, found=True, retracted=True),
        ))
        assert result.verdict == RETRACTED
        assert result.disagreement is True

    def test_disagreement_is_recorded_in_details_json(self):
        """Showing the disagreement is the credibility feature: competitors
        present a single boolean."""
        result = resolve(answers(
            mirror("Retraction"),
            upstream(SOURCE_OPENALEX, found=True, retracted=False),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        payload = result.to_details_json()
        assert payload["disagreement"] is True
        assert payload["sources"][SOURCE_MIRROR]["retracted"] is True
        assert payload["sources"][SOURCE_OPENALEX]["retracted"] is False

    def test_an_absent_record_is_not_a_disagreement(self):
        """A source that has never heard of the paper is not contradicting one
        that has — it simply has nothing to say."""
        result = resolve(answers(
            mirror("Retraction"),
            upstream(SOURCE_OPENALEX, found=False, retracted=None),
            upstream(SOURCE_CROSSREF, found=False, retracted=None),
        ))
        assert result.verdict == RETRACTED
        assert result.disagreement is False

    def test_agreement_on_clean_is_not_a_disagreement(self):
        result = resolve(answers(
            mirror(None),
            upstream(SOURCE_OPENALEX, found=True, retracted=False),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        assert result.disagreement is False
        assert result.verdict == CLEAN


# ===========================================================================
# THE documented deviation
# ===========================================================================

class TestReinstatementConflict:
    """docs/06 §2 STEP 1 says a later Reinstatement means NOT retracted; §2
    RESOLUTION says any positive means RETRACTED and disagreement fails safe to
    RETRACTED. Those collide exactly here.
    """

    def test_reinstatement_downgrades_a_lagging_upstream_positive(self):
        """Following RESOLUTION literally would report a reinstated paper as
        retracted — the very false positive that handling Reinstatement exists to
        prevent, on a paper whose retraction was itself withdrawn."""
        result = resolve(answers(
            mirror("Reinstatement"),
            upstream(SOURCE_OPENALEX, found=True, retracted=True),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        assert result.verdict == CONCERN, (
            "a reinstated paper must not be reported as RETRACTED"
        )
        assert result.disagreement is True

    def test_the_deviation_is_explained_in_the_notes(self):
        """A deviation the user cannot see is indistinguishable from a bug."""
        result = resolve(answers(
            mirror("Reinstatement"),
            upstream(SOURCE_OPENALEX, found=True, retracted=True),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        combined = " ".join(result.notes)
        assert "REINSTATEMENT" in combined
        assert "system of record" in combined

    def test_reinstatement_with_no_conflict_is_still_concern_not_clean(self):
        """A reinstated paper is not "no issues found". A citing author should
        know it was retracted and reinstated."""
        result = resolve(answers(
            mirror("Reinstatement"),
            upstream(SOURCE_OPENALEX, found=True, retracted=False),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        assert result.verdict == CONCERN
        assert result.disagreement is False

    def test_a_later_retraction_after_reinstatement_is_retracted(self):
        """Reinstated in 2023, retracted again in 2024. The LATEST notice wins,
        so the mirror itself reports retracted and there is no deviation to
        apply."""
        answer = interpret_mirror_notices([
            {"nature": "Retraction", "retraction_date": date(2024, 1, 1)},
            {"nature": "Reinstatement", "retraction_date": date(2023, 1, 1)},
        ])
        result = resolve(answers(
            answer,
            upstream(SOURCE_OPENALEX, found=True, retracted=True),
            upstream(SOURCE_CROSSREF, found=True, retracted=True),
        ))
        assert result.verdict == RETRACTED


# ===========================================================================
# Degraded operation
# ===========================================================================

class TestDegradedOperation:
    def test_openalex_down_still_produces_a_verdict(self):
        """docs/03 §6: a degraded answer, honestly labelled, always beats a
        confident wrong answer or a spinner that never resolves."""
        result = resolve(answers(
            mirror("Retraction"),
            upstream(SOURCE_OPENALEX, found=None, retracted=None, error="503"),
            upstream(SOURCE_CROSSREF, found=True, retracted=True),
        ))
        assert result.verdict == RETRACTED
        assert result.is_degraded is True
        assert result.sources_consulted == 2

    def test_degradation_is_surfaced_in_details_json(self):
        """The UI must say which sources were unavailable rather than presenting
        a two-source answer as a three-source one."""
        result = resolve(answers(
            mirror(None),
            upstream(SOURCE_OPENALEX, found=None, retracted=None, error="timeout"),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ))
        payload = result.to_details_json()
        assert payload["degraded"] is True
        assert payload["sources_consulted"] == 2
        assert "timeout" in payload["sources"][SOURCE_OPENALEX]["error"]
        assert any("could not be reached" in n for n in payload["notes"])

    def test_upstream_exception_is_captured_not_propagated(self):
        """One flaky upstream must not fail a whole submission."""
        class ExplodingOpenAlex:
            def get_work_by_doi(self, _doi):
                raise UpstreamUnavailable("openalex is down")

        waterfall = RetractionWaterfall(openalex_client=ExplodingOpenAlex())
        result = waterfall.check(
            "10.1234/abc",
            mirror_notices=[{"nature": "Retraction",
                             "retraction_date": date(2024, 1, 1)}],
        )
        assert result.verdict == RETRACTED
        assert result.is_degraded is True
        assert "UpstreamUnavailable" in result.sources[SOURCE_OPENALEX].error

    def test_skip_upstreams_still_runs_the_local_mirror(self):
        """docs/11 §5: LOCAL RETRACTION CHECKS ARE NEVER PAUSED. They need no
        credits, which is the whole point of DECISIONS.md A7 making our database
        the system of record."""
        waterfall = RetractionWaterfall()
        result = waterfall.check(
            "10.1234/abc",
            mirror_notices=[{"nature": "Retraction",
                             "retraction_date": date(2024, 1, 1)}],
            skip_upstreams=True,
        )
        assert result.verdict == RETRACTED
        assert result.sources[SOURCE_MIRROR].answered is True
        assert result.sources[SOURCE_OPENALEX].answered is False


# ===========================================================================
# Credit efficiency
# ===========================================================================

class TestCreditEfficiency:
    def test_a_prefetched_work_avoids_a_second_openalex_call(self):
        """docs/06 §2 STEP 2 prefers reusing the Work already fetched during
        matching. At 1 credit per singleton the saving is real."""
        from app.clients.openalex import OpenAlexClient, parse_work

        session = FakeSession(FakeResponse(200, openalex_work()))
        client = OpenAlexClient("k", redis_client=FakeRedis(), session=session)
        waterfall = RetractionWaterfall(openalex_client=client)

        waterfall.check(
            "10.1234/abc",
            openalex_work=parse_work(openalex_work(is_retracted=False)),
        )

        assert session.call_count == 0
        assert client.credit_status().consumed == 0

    def test_without_a_prefetched_work_it_fetches_once(self):
        from app.clients.openalex import OpenAlexClient

        session = FakeSession(FakeResponse(200, openalex_work()))
        client = OpenAlexClient("k", redis_client=FakeRedis(), session=session)
        waterfall = RetractionWaterfall(openalex_client=client)

        waterfall.check("10.1234/abc")

        assert session.call_count == 1
        assert client.credit_status().consumed == 1


# ===========================================================================
# Freshness
# ===========================================================================

class TestMirrorFreshness:
    def test_age_is_computed_from_the_last_successful_ingest(self):
        past = datetime.now(timezone.utc) - timedelta(days=3)
        assert mirror_age_days(past) == 3

    def test_naive_timestamps_are_treated_as_utc(self):
        """MySQL DATETIME columns are timezone-naive."""
        naive = (datetime.now(timezone.utc) - timedelta(days=5)).replace(tzinfo=None)
        assert mirror_age_days(naive) == 5

    def test_unknown_ingest_time_yields_none(self):
        assert mirror_age_days(None) is None

    def test_future_timestamp_clamps_to_zero(self):
        future = datetime.now(timezone.utc) + timedelta(days=2)
        assert mirror_age_days(future) == 0

    @pytest.mark.parametrize("age,stale", [(0, False), (7, False), (8, True),
                                           (30, True)])
    def test_staleness_threshold_is_seven_days(self, age, stale):
        """docs/06 §6: >7 days warrants an amber banner."""
        result = resolve(
            answers(mirror(None),
                    upstream(SOURCE_OPENALEX, found=True, retracted=False),
                    upstream(SOURCE_CROSSREF, found=True, retracted=False)),
            mirror_age_days=age,
        )
        assert result.mirror_is_stale is stale

    def test_age_reaches_details_json(self):
        result = resolve(
            answers(mirror(None),
                    upstream(SOURCE_OPENALEX, found=True, retracted=False),
                    upstream(SOURCE_CROSSREF, found=True, retracted=False)),
            mirror_age_days=12,
        )
        payload = result.to_details_json()
        assert payload["mirror_age_days"] == 12
        assert payload["mirror_stale"] is True


# ===========================================================================
# details_json shape
# ===========================================================================

class TestDetailsJson:
    def test_has_the_shape_docs_06_specifies(self):
        result = resolve(answers(
            mirror("Retraction"),
            upstream(SOURCE_OPENALEX, found=True, retracted=True),
            upstream(SOURCE_CROSSREF, found=True, retracted=False),
        ), mirror_age_days=1)
        payload = result.to_details_json()

        assert set(payload["sources"]) == {
            SOURCE_MIRROR, SOURCE_OPENALEX, SOURCE_CROSSREF
        }
        for key in ("disagreement", "mirror_age_days", "checked_at",
                    "found_anywhere", "degraded", "sources_consulted"):
            assert key in payload

    def test_mirror_detail_carries_the_reason_vocabulary(self):
        """The reasons come from the 1NF junction table, joined in the repository
        query — the packed-string design could not have supplied them searchably."""
        result = resolve(answers(
            mirror("Retraction"),
            upstream(SOURCE_OPENALEX, found=True, retracted=True),
            upstream(SOURCE_CROSSREF, found=True, retracted=True),
        ))
        assert result.to_details_json()["sources"][SOURCE_MIRROR]["reasons"] \
            == "Paper Mill"

    def test_is_json_serialisable(self):
        """It is stored in a MySQL JSON column, so it must actually serialise."""
        import json

        result = resolve(answers(
            mirror("Retraction"),
            upstream(SOURCE_OPENALEX, found=True, retracted=True),
            upstream(SOURCE_CROSSREF, found=False, retracted=None),
        ), mirror_age_days=2)
        assert json.loads(json.dumps(result.to_details_json()))["disagreement"] \
            is False
